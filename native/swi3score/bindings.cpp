// pybind11 bindings for the SWI3S decode core (module `swi3score`).
//
// RULE (Guard.h): a call made in the wrong state raises RuntimeError naming the call and the
// state; no call waits for another; a result handed to Python stays valid, and unchanged, until
// Python drops it; nothing a Python caller does from any thread crashes the process. Every
// method of a Decoder, a sample source or a VcdScanner takes its claim from the state table
// below, which swi3score._call_states() returns.

#include <cerrno>
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>
#include <pybind11/numpy.h>

#include <algorithm>          // std::copy, std::sort
#include <array>
#include <atomic>             // the edges-checked test counter
#include <limits>             // decode_saleae_v3_deltas overflow bound
#include <map>
#include <tuple>
#include <type_traits>
#include <utility>
#include <vector>
#include <memory>             // pyOwner()

#include "ISampleSource.h"
#include "TransitionSampleSource.h"
#include "DlvSampleSource.h"
#include "Decoder.h"
#include "Demo.h"
#include "C8b10bDecoder.h"
#include "CCommandTransportParser.h"
#include "CCrc16.h"
#include "CRegisterModel.h"
#include "SosFilter.h"
#include "VcdReader.h"

namespace py = pybind11;
using namespace swi3score;

// A row crosses the binding as a signed 64-bit value on every platform (a C long is 32 bits
// on Windows): the domain session.DECODE_INPUT_DOMAINS states for ssp_row and the bus rows.
template <class T>
constexpr bool kHoldsARow = std::is_same_v<T, std::int64_t> || std::is_same_v<T, long long>;
static_assert(kHoldsARow<decltype(DecoderSettings::sspRow)>, "ssp_row holds 64 bits");
static_assert(kHoldsARow<decltype(CommandRec::busRow)>, "bus_row holds 64 bits");
static_assert(kHoldsARow<decltype(CommandRec::effectiveRow)>, "effective_row holds 64 bits");
static_assert(kHoldsARow<decltype(SymbolRec::row)>, "a symbol's row holds 64 bits");
static_assert(kHoldsARow<decltype(SegmentRec::rowBase)>, "row_base holds 64 bits");

static py::dict commandToDict(const CommandRec& c)
{
    py::dict d;
    d["command"] = c.command;
    d["phase"] = c.phase;
    d["header_valid"] = c.headerValid;
    d["device_mask"] = c.deviceMask;
    d["has_manager_packet"] = c.hasManagerPacket;
    d["packet_length"] = c.packetLength;
    d["opcode"] = c.opcode;
    d["has_address"] = c.hasAddress;
    d["address"] = c.address;
    d["data"] = py::bytes(reinterpret_cast<const char*>(c.data.data()), c.data.size());
    d["crc_valid"] = c.crcValid;
    d["peripheral_response"] = c.peripheralResponse;
    d["manager_response"] = c.managerResponse;
    d["is_commit"] = c.isCommit;
    d["commit_confirmed"] = c.commitConfirmed;
    d["has_sync_point"] = c.hasSyncPoint;
    d["row_delay"] = c.rowDelay;
    d["group_mask"] = c.groupMask;
    if (c.hasPingStatus) {
        py::list ps;
        for (int i = 0; i < 12; ++i) ps.append(c.pingStatus[i]);
        d["ping_status"] = ps;
    } else {
        d["ping_status"] = py::none();
    }
    d["has_read_data"] = c.hasReadData;
    d["read_data"] = py::bytes(reinterpret_cast<const char*>(c.readData.data()), c.readData.size());
    d["read_data_crc_valid"] = c.readDataCrcValid;
    // ERROR: a WriteA32 to an EnableCh _CURR (0xC1/0xD0/0xD1) register address while the
    // addressed port's Interval != 0 (Interval > 1 Row) — see CommandRec::enablechCurrError.
    d["enablech_curr_error"] = c.enablechCurrError;
    // A single-ranked control register of a running port changed (a programming error,
    // not a protocol error) — see CommandRec::runningPortWriteError.
    d["running_port_write_error"] = c.runningPortWriteError;
    // A write covered a read-only byte (a programming error) — see
    // CommandRec::readOnlyWriteError.
    d["read_only_write_error"] = c.readOnlyWriteError;
    // A sync-point command's Row_Delay was outside 14..15, so it had no effect (a
    // programming error) — see CommandRec::rowDelayError.
    d["row_delay_error"] = c.rowDelayError;
    // ERROR: this command's SSP was unexpected — mid interval, or mid skip pattern
    // (Section 9.1.6.2.1) — see CommandRec::unexpectedSspError.
    d["unexpected_ssp_error"] = c.unexpectedSspError;
    d["unexpected_ssp_mid_interval"] = c.unexpectedSspMidInterval;
    d["bus_row"] = c.busRow;
    d["effective_row"] = c.effectiveRow;   // SSP row a confirmed sync-commit takes effect (-1 otherwise)
    d["start_sample"] = c.startSample;
    d["end_sample"] = c.endSample;
    return d;
}

static py::dict gridCellToDict(const GridCell& c)
{
    py::dict d;
    d["row"] = c.row;
    d["col"] = c.col;
    d["dp"] = c.dp;
    d["device"] = c.device;
    d["channel"] = c.channel;
    d["slot"] = c.slot;
    d["sample_here"] = c.sampleHere;
    d["is_cds"] = c.isCds;
    d["is_source"] = c.isSource;
    d["sample"] = c.sample;
    d["bit"] = c.bit;
    d["scrambler"] = c.scramblerEn;
    d["port_mode"] = c.portMode;
    return d;
}

// Serialize a decoded config to visualizer-CSV-ready fields (BusConfig attr names).
// Shared by decoder.config_dataports() (final config) and config_from_commands()
// (as-of-cursor config), so both export identically.
static py::dict configToDict(const SwI3sConfig& cfg)
{
    py::dict out;
    out["num_columns"] = cfg.NumColumns;
    out["skipping_denominator"] = cfg.SkippingDenominator;
    out["phy3_enabled"] = cfg.PHY3Enabled;
    out["row_rate_khz"] = cfg.RowRateKHz;
    out["description"] = cfg.description;
    out["s0_width"] = cfg.S0Width;
    out["s1_tail_width"] = cfg.S1TailWidth;
    out["enforce_s1_handover"] = cfg.S1Handover;
    out["rows_to_draw"] = cfg.RowsToDraw;
    out["enforce_cds_handover"] = cfg.EnforceCdsHandover;
    // Control Data Stream. Exported under the BusConfig attribute names so a decoded
    // capture round-trips into an authoring CSV with its CDS settings intact — the other
    // half of registersFromConfig, which writes them.
    //
    // THE MANAGER SLOT (index 0) IS ALWAYS THE DEFAULT on this path. Only peripherals have
    // an addressable CDS block, so nothing on the wire reveals how the Manager drives the
    // CDS; see CRegisterModel::BuildConfig.
    out["cds_bit_width"] = cfg.CdsBitWidth;
    out["cds_guard_enable"] = py::cast(cfg.CdsGuardEnable);
    out["cds_guard_polarity"] = py::cast(cfg.CdsGuardPolarity);
    out["cds_tail"] = py::cast(cfg.CdsTailWidth);
    out["cds_drive_type"] = py::cast(cfg.CdsDriveType);
    out["cds_end_drive_early"] = py::cast(cfg.CdsEndDriveEarly);
    py::list dps;
    for (const auto& dp : cfg.dps) {
        py::dict e;
        e["enabled"] = dp.Enabled;
        e["device_number"] = dp.deviceNum;
        e["dp_number"] = dp.dpNumber;
        e["enable_ch"] = dp.EnableCh;
        e["channel_grouping"] = dp.ChannelGrouping;
        e["spacing"] = dp.Spacing;
        e["sample_size"] = dp.SampleSize;
        e["sample_grouping"] = dp.SampleGrouping;
        e["interval"] = dp.Interval;
        e["skipping_numerator"] = dp.SkippingNumerator;
        e["offset"] = dp.Offset;
        e["horizontal_start"] = dp.HorizontalStart;
        e["horizontal_count"] = dp.HorizontalCount;
        e["tail_width"] = dp.TailWidth;
        e["bit_width"] = dp.BitWidth;
        e["port_direction"] = dp.PortDirection;
        e["guard_enable"] = dp.GuardEnable;
        e["guard_polarity"] = dp.GuardPolarity;
        e["sub_row_interval"] = dp.SubRowInterval;
        e["flow_mode"] = dp.FlowMode;
        e["flow_control_delay"] = dp.FlowControlDelay;
        e["port_mode"] = dp.PortMode;
        e["scrambler_en"] = dp.ScramblerEn;
        e["fcp_horizontal_start"] = dp.FCP_HorizontalStart;
        e["fcp_bit_width"] = dp.FCP_BitWidth;
        e["fcp_tail_width"] = dp.FCP_TailWidth;
        e["fcp_offset"] = dp.FCP_Offset;
        e["fcp_guard_enable"] = dp.FCP_GuardEnable;
        e["fcp_guard_polarity"] = dp.FCP_GuardPolarity;
        e["fcp_scrambler_en"] = dp.FCP_ScramblerEn;
        e["enforce_handover"] = dp.EnforceHandover;
        e["name"] = dp.name;
        e["display_letters"] = dp.displayFields;
        dps.append(e);
    }
    out["dataports"] = dps;
    return out;
}

// A read config CSV for read_config: its fields, its cells and its warnings.
struct ConfigRead
{
    py::dict fields;
    int columnCount = 0;
    py::list cells;
    py::list warnings;
};

static ConfigRead readConfig(const SwI3sConfig& cfg)
{
    static const char* const kStatus[] = {"as_written", "blank", "not_a_number", "out_of_domain"};
    ConfigRead r;
    r.fields = configToDict(cfg);
    r.columnCount = cfg.columnCount();
    for (const ConfigCell& c : cfg.cells) {
        py::object value;
        switch (c.kind) {
        case ConfigCell::Whole: value = py::int_(c.whole); break;
        case ConfigCell::Flag: value = py::bool_(c.whole != 0); break;
        case ConfigCell::Decimal: value = py::float_(c.decimal); break;
        case ConfigCell::Text: value = py::str(c.raw); break;
        }
        r.cells.append(py::make_tuple(c.line, c.key, c.column,
                                      c.raw, value, kStatus[c.status]));
    }
    for (const std::string& w : cfg.warnings) r.warnings.append(w);
    return r;
}

// Register writes (device, address, value) as Python tuples.
static py::list registerWrites(const std::vector<std::tuple<int, std::uint32_t, int>>& writes)
{
    py::list out;
    for (const auto& t : writes) out.append(py::make_tuple(std::get<0>(t), std::get<1>(t), std::get<2>(t)));
    return out;
}

static py::dict audioToDict(const AudioRec& a)
{    py::dict d;
    d["dp"] = a.dp;
    d["device"] = a.deviceNum;
    d["channel"] = a.channel;
    d["value"] = a.value;
    d["sample_size"] = a.sampleSize;
    d["index"] = a.index;
    d["start_sample"] = a.startSample;
    d["end_sample"] = a.endSample;
    d["flow_mode"] = a.flowMode;
    d["drq_sample"] = a.drqSample;
    d["transport_row"] = a.transportRow;
    return d;
}

// ---- integer arguments: each is checked against its declared range ----

// A DLV decode's recovered row log (DlvSampleSource.row_log), each array its own copy.
struct RowLog
{
    py::array rowSync, firstUi, uiSamples;
    std::uint64_t uiCount = 0;
};

// A read-only numpy copy of `v` that owns its memory.
template <class T>
static py::array owned(const std::vector<T>& v)
{
    py::array_t<T> a(static_cast<py::ssize_t>(v.size()), v.data());
    a.attr("setflags")(py::arg("write") = false);
    return a;
}

static PyObject* numpyBool()
{
    static PyObject* t = py::object(py::module_::import("numpy").attr("bool_")).release().ptr();
    return t;
}

static bool isBool(py::handle v)
{
    return PyBool_Check(v.ptr()) || PyObject_IsInstance(v.ptr(), numpyBool()) == 1;
}

// An integer argument as T. Refuses bool, converts with operator.index (so NumPy integers are
// accepted), compares the exact Python integer with lo..hi and raises ValueError quoting the
// value as passed when it is outside; a non-integer raises TypeError naming the argument.
template <class T>
T checkedArg(py::handle v, long long lo, unsigned long long hi, const char* fn, const char* arg)
{
    if (isBool(v))
        throw py::type_error(std::string(fn) + ": " + arg + " must be an integer, not bool");
    py::object i = py::reinterpret_steal<py::object>(PyNumber_Index(v.ptr()));
    if (!i) {
        PyErr_Clear();
        throw py::type_error(std::string(fn) + ": " + arg + " must be an integer, not " +
                             Py_TYPE(v.ptr())->tp_name);
    }
    py::object loObj = py::reinterpret_steal<py::object>(PyLong_FromLongLong(lo));
    py::object hiObj = py::reinterpret_steal<py::object>(PyLong_FromUnsignedLongLong(hi));
    if (PyObject_RichCompareBool(i.ptr(), loObj.ptr(), Py_LT) == 1 ||
        PyObject_RichCompareBool(i.ptr(), hiObj.ptr(), Py_GT) == 1) {
        std::string r = py::repr(v).cast<std::string>();
        if (r.size() > 48) r = r.substr(0, 45) + "...";
        throw py::value_error(std::string(fn) + ": " + arg + " " + r + " is outside " +
                              std::to_string(lo) + ".." + std::to_string(hi));
    }
    if constexpr (std::is_signed_v<T>)
        return static_cast<T>(PyLong_AsLongLong(i.ptr()));
    else
        return static_cast<T>(PyLong_AsUnsignedLongLong(i.ptr()));
}

// checkedArg over T's whole range.
template <class T>
T intArg(py::handle v, const char* fn, const char* arg)
{
    return checkedArg<T>(v, static_cast<long long>(std::numeric_limits<T>::min()),
                         static_cast<unsigned long long>(std::numeric_limits<T>::max()), fn, arg);
}

// A bool argument; anything else raises TypeError naming it.
static bool boolArg(py::handle v, const char* fn, const std::string& arg)
{
    if (!isBool(v)) throw py::type_error(std::string(fn) + ": " + arg + " must be a bool");
    return PyObject_IsTrue(v.ptr()) == 1;
}

// One value of a list argument as T: an integer through intArg, a bool through boolArg.
template <class T>
static T elementArg(py::handle v, const char* fn, const std::string& arg)
{
    if constexpr (std::is_same_v<T, bool>)
        return boolArg(v, fn, arg);
    else
        return intArg<T>(v, fn, arg.c_str());
}

template <class T> struct IsTupleLike : std::false_type {};
template <class... T> struct IsTupleLike<std::tuple<T...>> : std::true_type {};
template <class A, class B> struct IsTupleLike<std::pair<A, B>> : std::true_type {};

static bool isListLike(py::handle v)
{
    return PySequence_Check(v.ptr()) && !py::isinstance<py::str>(v) &&
           !py::isinstance<py::bytes>(v);
}

// One item of a list argument as the tuple E, each value through elementArg (named arg[j]).
template <class E, std::size_t... J>
static E tupleArg(py::handle v, const char* fn, const std::string& arg, std::index_sequence<J...>)
{
    constexpr std::size_t n = sizeof...(J);
    if (!isListLike(v) || PySequence_Size(v.ptr()) != static_cast<Py_ssize_t>(n))
        throw py::type_error(std::string(fn) + ": " + arg + " must be a tuple of " +
                             std::to_string(n) + " values");
    const py::sequence t = py::reinterpret_borrow<py::sequence>(v);
    // Braced initialisation converts the values in order, so the first bad one is named.
    return E{elementArg<std::tuple_element_t<J, E>>(t[J], fn, arg + "[" + std::to_string(J) + "]")...};
}

// A list argument of integers, bools or tuples of them: each value through elementArg, named
// arg[i] or arg[i][j] when it is refused.
template <class E>
static std::vector<E> listArg(py::handle v, const char* fn, const char* arg)
{
    if (!isListLike(v))
        throw py::type_error(std::string(fn) + ": " + arg + " must be a list, not " +
                             Py_TYPE(v.ptr())->tp_name);
    const py::sequence items = py::reinterpret_borrow<py::sequence>(v);
    std::vector<E> out;
    out.reserve(items.size());
    for (std::size_t i = 0; i < items.size(); ++i) {
        const std::string name = std::string(arg) + "[" + std::to_string(i) + "]";
        const py::object item = items[i];
        if constexpr (IsTupleLike<E>::value)
            out.push_back(tupleArg<E>(item, fn, name,
                                      std::make_index_sequence<std::tuple_size_v<E>>{}));
        else
            out.push_back(elementArg<E>(item, fn, name));
    }
    return out;
}

// Write/commit/read command dicts (keys is_write, is_commit, is_read, commit_confirmed,
// device_mask, address, data, group_mask) as the register-model replay. Every replay binding
// converts its commands here; only registers_from_commands applies the reads.
static std::vector<CommandReplay> toCommandReplay(const std::vector<py::dict>& cmds)
{
    std::vector<CommandReplay> replay;
    replay.reserve(cmds.size());
    for (const auto& d : cmds) {
        CommandReplay r;
        r.isWrite = d.contains("is_write") && d["is_write"].cast<bool>();
        r.isCommit = d.contains("is_commit") && d["is_commit"].cast<bool>();
        r.isRead = d.contains("is_read") && d["is_read"].cast<bool>();
        r.commitConfirmed = d.contains("commit_confirmed") &&
                            d["commit_confirmed"].cast<bool>();
        if (d.contains("device_mask"))
            r.deviceMask = intArg<std::uint16_t>(d["device_mask"], "commands", "device_mask");
        if (d.contains("address"))
            r.address = intArg<std::uint32_t>(d["address"], "commands", "address");
        if (d.contains("group_mask"))
            r.groupMask = intArg<std::uint16_t>(d["group_mask"], "commands", "group_mask");
        if (d.contains("data")) {
            py::bytes b = d["data"].cast<py::bytes>();
            std::string s = b;
            r.data.assign(s.begin(), s.end());
        }
        replay.push_back(std::move(r));
    }
    return replay;
}

// A DecoderSettings integer field, set through checkedArg over its type's range.
template <class T>
static auto settingsInt(T DecoderSettings::*field, const char* name)
{
    return [field, name](DecoderSettings& s, py::handle v) {
        s.*field = intArg<T>(v, "DecoderSettings", name);
    };
}

// A DecoderSettings list field, set through listArg.
template <class E>
static auto settingsList(std::vector<E> DecoderSettings::*field, const char* name)
{
    return [field, name](DecoderSettings& s, py::handle v) {
        s.*field = listArg<E>(v, "DecoderSettings", name);
    };
}

template <class T>
static auto settingsGet(T DecoderSettings::*field)
{
    return [field](const DecoderSettings& s) { return s.*field; };
}

template <class T> struct TypeTag { using type = T; };

// One argument of a demo generator: an integer's range, and the default (none: required).
// It has no default constructor, so a generator's argument list names every parameter.
struct DemoArg {
    DemoArg(const char* n, long long l, long long h, py::object d)
        : name(n), lo(l), hi(h), dflt(std::move(d)) {}
    const char* name;
    long long lo;
    long long hi;
    py::object dflt;
};

static DemoArg num(const char* name, long long lo, long long hi, py::object dflt = py::object())
{
    return DemoArg(name, lo, hi, std::move(dflt));
}

static DemoArg opt(const char* name, py::object dflt) { return DemoArg(name, 0, 0, std::move(dflt)); }

template <class P>
static std::decay_t<P> demoValue(py::handle v, const DemoArg& a, const char* fn)
{
    using T = std::decay_t<P>;
    if constexpr (std::is_same_v<T, bool>) {
        if (!isBool(v))
            throw py::type_error(std::string(fn) + ": " + a.name + " must be a bool");
        return PyObject_IsTrue(v.ptr()) == 1;
    } else if constexpr (std::is_integral_v<T>) {
        return checkedArg<T>(v, a.lo, static_cast<unsigned long long>(a.hi), fn, a.name);
    } else {
        static_assert(std::is_same_v<T, std::string>);
        if (!py::isinstance<py::str>(v))
            throw py::type_error(std::string(fn) + ": " + a.name + " must be a str");
        return v.cast<T>();
    }
}

template <class R, class... P, std::size_t... I>
static py::object callDemo(R (*fn)(P...), const std::vector<py::object>& vals,
                           const std::array<DemoArg, sizeof...(P)>& args, const char* name,
                           std::index_sequence<I...>)
{
    // Braced initialisation converts the arguments in order, so the first bad one is named.
    std::tuple<std::decay_t<P>...> t{demoValue<P>(vals[I], args[I], name)...};
    if constexpr (std::is_base_of_v<py::object, R>)
        return std::apply(fn, t);
    else
        return py::cast(std::apply(fn, t));
}

// Registers a demo generator: binds its arguments by name with their defaults, converts each
// integer through checkedArg on its declared range, writes the signature line of the docstring
// and records the ranges in swi3score.demo_arg_domains. Each end of a range is a value some
// call of the generator accepts, the other arguments chosen to suit it; a value past it is one
// no call accepts. `args` holds one DemoArg per
// parameter of `fn`; a list of another length does not compile.
template <class R, class... P>
static void defDemo(py::module_& m, py::dict& domains, const char* name, R (*fn)(P...),
                    std::array<DemoArg, sizeof...(P)> args, const char* doc)
{
    std::string sig = std::string(name) + "(";
    py::dict dom;
    std::size_t k = 0;
    auto describe = [&](auto tag, const DemoArg& a) {
        using T = typename decltype(tag)::type;
        sig += std::string(k++ ? ", " : "") + a.name;
        if constexpr (std::is_same_v<T, bool>) {
            sig += ": bool";
        } else if constexpr (std::is_integral_v<T>) {
            sig += ": int " + std::to_string(a.lo) + ".." + std::to_string(a.hi);
            dom[a.name] = py::make_tuple(a.lo, a.hi);
        } else {
            sig += ": str";
        }
        if (a.dflt) sig += " = " + py::repr(a.dflt).cast<std::string>();
    };
    std::size_t idx = 0;
    (describe(TypeTag<std::decay_t<P>>{}, args[idx++]), ...);
    sig += ")\n\nEach integer argument raises ValueError outside its range and TypeError for "
           "a bool or a non-integer.\n\n";
    domains[name] = dom;
    m.def(name, [fn, args, name](py::args a, py::kwargs kw) {
        if (a.size() > args.size())
            throw py::type_error(std::string(name) + " takes at most " +
                                 std::to_string(args.size()) + " arguments");
        std::vector<py::object> vals(args.size());
        for (std::size_t i = 0; i < a.size(); ++i) vals[i] = a[i];
        for (auto item : kw) {
            const std::string key = py::str(item.first);
            std::size_t i = 0;
            while (i < args.size() && key != args[i].name) ++i;
            if (i == args.size())
                throw py::type_error(std::string(name) + " got an unexpected keyword argument '" +
                                     key + "'");
            if (vals[i])
                throw py::type_error(std::string(name) + " got multiple values for '" + key + "'");
            vals[i] = py::reinterpret_borrow<py::object>(item.second);
        }
        for (std::size_t i = 0; i < args.size(); ++i) {
            if (vals[i]) continue;
            if (!args[i].dflt)
                throw py::type_error(std::string(name) + " missing argument '" + args[i].name + "'");
            vals[i] = args[i].dflt;
        }
        return callDemo(fn, vals, args, name, std::index_sequence_for<P...>{});
    }, (sig + doc).c_str());
}

static py::dict demoLevelsPhy3(int n, int cdsColumn)
{
    DemoLevels d = MakeDemoLevelsPhy3(n, cdsColumn);
    py::dict out;
    out["levels"] = d.levels;
    out["row_columns"] = d.rowColumns;
    return out;
}

// ---- the state table: the states in which each call is allowed (Guard.h) ----
constexpr States kResults = bit(State::Done) | bit(State::Released);
// A window read (decode_symbols, bit_samples_window) reads a source no run is reading. It
// leaves a Decoded source Decoded and any other Consumed: a Decoder never runs over a source
// whose cursor a window read moved.
constexpr States kWindowSource = bit(State::Idle) | bit(State::Consumed) | bit(State::Decoded);

static const std::map<std::string, States>& callStates()
{
    static const std::map<std::string, States> table = {
        {"Decoder.run", bit(State::Idle)},
        {"Decoder.run.source", bit(State::Idle)},
        {"Decoder.audio", bit(State::Done)},
        {"Decoder.audio_columns", bit(State::Done)},
        {"Decoder.release_audio", bit(State::Done)},
        {"Decoder.audio_released", kAnyState},
        {"Decoder.progress_uis", kAnyState},
        {"Decoder.total_uis", kAnyState},
        {"Decoder.progress", kAnyState},
        {"Decoder.request_stop", kAnyState},
        {"Decoder.stopped", kAnyState},
        {"Decoder.cancel", kAnyState},
        {"Decoder.cancelled", kAnyState},
        {"Decoder.audio_count", kResults},
        {"Decoder.audio_capacity", kResults},
        {"Decoder.commands", kResults},
        {"Decoder.flow_control_stats", kResults},
        {"Decoder.column_count", kResults},
        {"Decoder.row_rate_khz", kResults},
        {"Decoder.measured_ui_rate_hz", kResults},
        {"Decoder.segments", kResults},
        {"Decoder.bit_samples", kResults},
        {"Decoder.bit_samples_window", kResults},
        {"Decoder.bit_samples_window.source", kWindowSource},
        {"Decoder.checkpoint_descramblers", kResults},
        {"Decoder.grid_cells", kResults},
        {"Decoder.row_sync_samples", kResults},
        {"Decoder.guesses", kResults},
        {"Decoder.audio_sample_rates", kResults},
        {"Decoder.config_registers", kResults},
        {"Decoder.committed_registers", kResults},
        {"Decoder.config_dataports", kResults},
        {"decode_symbols", kWindowSource},
        {"DlvSampleSource.recovered_row_syncs", bit(State::Decoded)},
        {"DlvSampleSource.recovered_ui_samples", bit(State::Decoded)},
        {"DlvSampleSource.row_log", bit(State::Decoded)},
        {"VcdScanner.feed", bit(State::Idle)},
        {"VcdScanner.finish", bit(State::Idle)},
        {"VcdScanner.error", bit(State::Idle) | bit(State::Done) | bit(State::Consumed)},
        {"VcdScanner.capture_result", bit(State::Done)},
        {"VcdScanner.counts_result", bit(State::Done)},
    };
    return table;
}

static States allowed(const char* call) { return callStates().at(call); }

static const char* decoderHint(State s)
{
    switch (s) {
    case State::Idle: return "run() has not run";
    case State::Running: return "run() is in progress; only the progress, stop and cancel "
                                "members may be called";
    case State::Released: return "the decoded audio was released (release_audio) after being "
                                 "copied out; read the copy (Session.audio_columns() / "
                                 "Session.audio), not the decoder";
    default: return "run() has already run; build a new Decoder over a new source";
    }
}

static const char* sourceHint(State s)
{
    switch (s) {
    case State::Idle: return "this source has not been decoded; run a Decoder over it first";
    case State::Running: return "another call is reading this source";
    case State::Consumed: return "a window read has read this source and no Decoder ran over "
                                 "it; build a new source and run a Decoder over it";
    default: return "this source was already decoded; build a new source to decode again";
    }
}

static const char* scannerHint(State s)
{
    switch (s) {
    case State::Idle: return "the scan has not stopped (finish(), or a feed() that returned "
                             "1 or 2)";
    case State::Running: return "feed() is in progress";
    case State::Consumed: return "the edges were already handed over";
    default: return "the scan has stopped";
    }
}

static Shared reading(const Decoder& d, const char* call)
{
    return Shared(d.guard, call, allowed(call), decoderHint);
}

// A window read's claim on its source.
static Exclusive windowClaim(const ISampleSource& s, const char* call, bool deferred = false)
{
    return Exclusive(s.guard, call, allowed(call), State::Running, State::Consumed, sourceHint,
                     deferred, bit(State::Decoded));
}

static py::dict callStatesDict()
{
    py::dict out;
    static const State all[] = {State::Idle, State::Running, State::Done, State::Released,
                                State::Consumed, State::Decoded};
    for (const auto& [call, states] : callStates()) {
        std::string v;
        if (states == kAnyState) {
            v = "any";
        } else {
            for (State st : all)
                if (states & bit(st)) v += (v.empty() ? "" : "|") + std::string(stateName(st));
        }
        out[py::str(call)] = v;
    }
    return out;
}

static void requireMode(const VcdScanner& s, bool capture, const char* call)
{
    if (s.captureMode() != capture)
        throw std::runtime_error(std::string("swi3score: ") + call + " is for a " +
                                 (capture ? "capture" : "counts") + " scanner");
}

// An opaque owner handle for a C++ object that views a Python object's buffer: holds a
// reference to `obj` and drops it, under the GIL, when the last copy of the handle goes.
static std::shared_ptr<const void> pyOwner(py::object obj)
{
    auto* held = new py::object(std::move(obj));
    return std::shared_ptr<const void>(held, [](const void* p) {
        py::gil_scoped_acquire gil;
        delete static_cast<const py::object*>(p);
    });
}

// RULE: a native call reads a caller's buffer only through an immutable `bytes` owner or its
// own copy, so a decode is a function of the array's contents when the call was made.

// Checked edges: edges the core has checked (no negative value, none below the one before)
// and holds immutable, as a read-only uint64 array whose base is a capsule of this name over
// a CheckedEdges. Only checked_edges makes one. A capsule exports no buffer, so nothing can
// make the array writeable again.
static const char* const kCheckedEdgesName = "swi3score.checked_edges";
struct CheckedEdges {
    py::object owner;              // the checked array: bytes-owned, or the core's own copy
    const std::uint64_t* data;
    std::size_t n;
};

// The immutable owner the array's memory ends in, through its .base / memoryview .obj chain:
// a `bytes` object (`checked` null) or a CheckedEdges capsule (`checked` set); else none.
static bool immutableOwner(const py::array& a, const CheckedEdges** checked = nullptr)
{
    py::object o = py::reinterpret_borrow<py::object>(a);
    for (int depth = 0; depth < 64 && !o.is_none(); ++depth) {
        if (PyBytes_CheckExact(o.ptr())) return true;
        if (PyCapsule_IsValid(o.ptr(), kCheckedEdgesName)) {
            if (checked)
                *checked = static_cast<const CheckedEdges*>(
                    PyCapsule_GetPointer(o.ptr(), kCheckedEdgesName));
            return true;
        }
        if (PyMemoryView_Check(o.ptr())) o = o.attr("obj");
        else if (py::isinstance<py::array>(o)) o = o.attr("base");
        else return false;
    }
    return false;
}

// Is `a` a one-dimensional, C-contiguous uint64 run of whole elements of checked edges? Any
// such run is ascending and below 2**63, so a source views it unchecked.
static bool ofCheckedEdges(const py::array& a)
{
    const CheckedEdges* c = nullptr;
    if (a.ndim() != 1 || !a.dtype().is(py::dtype::of<std::uint64_t>()) ||
        !(a.flags() & py::array::c_style) ||
        !immutableOwner(a, &c) || !c)
        return false;
    const auto lo = reinterpret_cast<std::uintptr_t>(c->data);
    const auto p = reinterpret_cast<std::uintptr_t>(a.data());
    const auto size = static_cast<std::uintptr_t>(a.size()) * sizeof(std::uint64_t);
    return p >= lo && (p - lo) % sizeof(std::uint64_t) == 0 &&
           (p - lo) + size <= c->n * sizeof(std::uint64_t);
}

// Is `a` read as it is: a C-contiguous array of T whose memory a `bytes` object owns? Any
// other array a native call reads is copied first.
template <class T>
static bool viewable(const py::array& a)
{
    return a.dtype().is(py::dtype::of<T>()) && (a.flags() & py::array::c_style) && immutableOwner(a);
}

// Elements [off, off + n) of an argument converted to the C-contiguous array `c` of T (`c`
// is `arg` itself when no conversion was needed), read as the RULE above allows: viewed in `c`
// when `c` is viewable or a conversion that owns its memory, else copied. `hold` owns the
// memory `data` points into.
template <class T>
struct Held {
    py::array_t<T> hold;
    const T* data;
};

template <class T>
static Held<T> held(const py::handle& arg, const py::array_t<T>& c, std::size_t off,
                    std::size_t n)
{
    const T* p = c.data() + off;
    const bool converted = c.ptr() != arg.ptr() && c.owndata();
    if (converted || viewable<T>(c)) return {c, p};
    py::array_t<T> copy(static_cast<py::ssize_t>(n));
    std::copy(p, p + n, copy.mutable_data());
    return {copy, copy.data()};
}

// Raises Python exception `type` carrying `message` whole: a message passed as a C string
// (a pybind11 builtin exception's what()) ends at its first NUL character.
[[noreturn]] static void raiseWhole(PyObject* type, const std::string& message)
{
    PyErr_SetObject(type, py::str(message).ptr());
    throw py::error_already_set();
}

// The edge elements checked since the module loaded (_edges_checked, a test hook).
static std::atomic<std::uint64_t> sEdgesChecked{0};

// An edge argument as a C-contiguous uint64 array the caller holds as the owner of the
// source's view. A run of checked edges (ofCheckedEdges) is viewed as it is, unchecked; a
// C-contiguous uint64 array owned by `bytes` is viewed as it is and checked; any other
// unsigned, signed or bool array, or a list, is copied once and checked. The check raises
// TypeError for a floating-point or other dtype, then ValueError for an array that is not
// one-dimensional, a negative value, a value below the one before it (equal neighbours are
// kept), naming the index, and a value of 2**63 or more.
static py::array edgeArray(const py::handle& obj, const std::string& name)
{
    py::array a = py::array::ensure(obj);
    if (!a)
        raiseWhole(PyExc_TypeError, name + " is not an array of sample numbers");
    if (ofCheckedEdges(a)) return a;
    const char kind = a.dtype().kind();
    if (kind != 'i' && kind != 'u' && kind != 'b')
        raiseWhole(PyExc_TypeError, name + " has dtype " +
                                    py::str(a.dtype()).cast<std::string>() +
                                    "; edge arrays hold whole sample numbers (an unsigned or "
                                    "signed integer dtype)");
    if (a.ndim() != 1)
        raiseWhole(PyExc_ValueError, name + " is a " + std::to_string(a.ndim()) +
                                         "-dimensional array; an edge array is one-dimensional");
    py::array_t<std::uint64_t> out;
    if (kind == 'i') {
        auto i64 = py::array_t<std::int64_t, py::array::c_style | py::array::forcecast>::ensure(a);
        out = py::array_t<std::uint64_t>(i64.size());
        const std::int64_t* v = i64.data();
        std::uint64_t* o = out.mutable_data();
        for (py::ssize_t k = 0, n = i64.size(); k < n; ++k) {
            if (v[k] < 0)
                raiseWhole(PyExc_ValueError, name + " holds a negative sample number (" +
                                                 std::to_string(v[k]) + ") at index " +
                                                 std::to_string(k));
            o[k] = static_cast<std::uint64_t>(v[k]);
        }
    } else {
        auto u64 = py::array_t<std::uint64_t, py::array::c_style | py::array::forcecast>::ensure(a);
        out = held<std::uint64_t>(obj, u64, 0, static_cast<std::size_t>(u64.size())).hold;
    }
    const std::uint64_t* v = out.data();
    sEdgesChecked += static_cast<std::uint64_t>(out.size());
    for (py::ssize_t k = 1, n = out.size(); k < n; ++k)
        if (v[k] < v[k - 1])
            raiseWhole(PyExc_ValueError, name + " descends at index " + std::to_string(k) +
                                             " (" + std::to_string(v[k]) + " after " +
                                             std::to_string(v[k - 1]) + ")");
    if (out.size() > 0 && v[out.size() - 1] >= (std::uint64_t{1} << 63))
        raiseWhole(PyExc_ValueError, name + " holds the sample " +
                                         std::to_string(v[out.size() - 1]) + ", past 2**63 - 1");
    return std::move(out);
}

// decode_saleae_v3_deltas' buffer as a C-contiguous uint8 array. A buffer of single-byte
// integer items (bytes, bytearray, memoryview, mmap, a uint8 or int8 array) is its bytes,
// viewed where they lie; any other integer array or a list is its elements, each 0..255,
// copied. A buffer that is no NumPy array is read where it lies, so it must be C-contiguous.
// Raises TypeError for anything else, a non-integer element (a bool one included, in every
// kind of buffer) or a buffer that is not contiguous, and ValueError naming the first element
// outside 0..255.
static py::array_t<std::uint8_t> byteBuffer(py::handle obj)
{
    const std::string fn = "decode_saleae_v3_deltas: buf";
    py::array a;
    if (!py::isinstance<py::array>(obj) && PyObject_CheckBuffer(obj.ptr())) {
        const py::buffer_info info = py::reinterpret_borrow<py::buffer>(obj).request();
        if (info.itemsize != 1)
            throw py::type_error(fn + " is not a byte buffer: its items are " +
                                 std::to_string(info.itemsize) + " bytes wide");
        // A single-byte format: an optional byte-order mark, then the item code.
        const std::string code = info.format.substr(info.format.find_first_not_of("@=<>!"));
        if (code != "B" && code != "b" && code != "c")
            throw py::type_error(fn + " is not a byte buffer: its elements are of format '" +
                                 info.format + "', not integers");
        py::ssize_t step = 1;
        for (py::ssize_t k = info.ndim - 1; k >= 0; --k) {
            if (info.shape[k] > 1 && info.strides[k] != step)
                throw py::type_error(fn + " is not a byte buffer: its items are not "
                                          "contiguous");
            step *= info.shape[k];
        }
        a = py::module_::import("numpy").attr("frombuffer")(obj, "uint8");
    } else {
        a = py::array::ensure(obj);
        if (!a) throw py::type_error(fn + " is not a byte buffer");
    }
    const char kind = a.dtype().kind();
    if (kind != 'u' && kind != 'i')
        throw py::type_error(fn + " is not a byte buffer: its elements are " +
                             py::str(a.dtype()).cast<std::string>() + ", not integers");
    if (a.itemsize() == 1)
        return py::array_t<std::uint8_t, py::array::c_style | py::array::forcecast>::ensure(
            kind == 'u' ? py::object(a) : a.attr("view")("uint8"));
    const py::module_ np = py::module_::import("numpy");
    const py::array flat = a.attr("ravel")();
    const py::array lo = flat.attr("__lt__")(0), hi = flat.attr("__gt__")(255);
    const py::array bad = np.attr("flatnonzero")(np.attr("logical_or")(lo, hi));
    if (bad.size() > 0) {
        const auto k = bad.attr("__getitem__")(0).cast<py::ssize_t>();
        throw py::value_error(fn + " element " + std::to_string(k) + " is " +
                              py::str(flat.attr("__getitem__")(k)).cast<std::string>() +
                              ", outside 0..255");
    }
    return py::array_t<std::uint8_t, py::array::c_style | py::array::forcecast>::ensure(
        flat.attr("astype")("uint8"));
}

static const std::uint64_t* edgeData(const py::array& a)
{
    return static_cast<const std::uint64_t*>(a.data());
}

// A uint64 array over an EdgeArray's buffer, which it owns from then on (PyMem_RawFree).
static py::array_t<std::uint64_t> releaseEdges(EdgeArray& edges)
{
    const auto n = static_cast<py::ssize_t>(edges.size());
    std::uint64_t* p = edges.release();
    if (!p) return py::array_t<std::uint64_t>(0);
    py::capsule owner(p, [](void* q) { PyMem_RawFree(q); });
    return py::array_t<std::uint64_t>({n}, {static_cast<py::ssize_t>(sizeof(std::uint64_t))},
                                      p, owner);
}

// The notes of one kind on the two lines, as (line, count, first time) in the order of
// each line's first record.
static py::list vcdNotes(VcdScanner& s, VcdScanner::Note VcdScanner::Line::*kind)
{
    std::vector<std::pair<std::uint64_t, int>> order;
    for (int k = 0; k < 2; ++k)
        if ((s.line(k).*kind).count) order.emplace_back((s.line(k).*kind).order, k);
    std::sort(order.begin(), order.end());
    py::list out;
    for (const auto& o : order) {
        const VcdScanner::Note& rec = s.line(o.second).*kind;
        out.append(py::make_tuple(o.second, rec.count, rec.first));
    }
    return out;
}

PYBIND11_MODULE(swi3score, m)
{
    m.doc() = "SWI3S decode core: PHY1/PHY2 forwarded-clock (FBCSE) and PHY3 (DLV) bus decode.";

    // ABI version of the Python<->native interface; session._REQUIRED_SCORE_ABI states the
    // same number and rule. Bump it whenever a core built before a change would read, accept
    // or decode differently, once per release: a number no release carries yet is not bumped
    // again. swi3s_studio checks it at decode time and asks the user to rebuild a stale
    // module. tests/test_release_gate.py enforces the rule by a conservative proxy: when the
    // native sources (the .cpp, .h and .hpp under native/swi3score and the build files that
    // compile them, not README or other docs) changed since the last release tag reachable
    // from HEAD, the number is above that tag's.
    m.attr("score_abi") = 22;
    // Protocol constants the Python side repeats (session._MIN_COLUMNS/_MAX_COLUMNS,
    // dlv_detect.DLV_CDS_COLUMN and MIN_UI_SAMPLES); the tests pin each copy to these.
    m.attr("min_column_count") = swi3s::kMinColumnCount;
    m.attr("max_hub_depth") = swi3s::kMaxHubDepth;      // a hub depth above it reads as it
    m.attr("max_grid_rows") = kMaxGridRows;
    m.attr("max_demo_samples") = kMaxDemoSamplesPerChannel;   // every make_*_levels length
    m.attr("max_column_count") = swi3s::kMaxColumnCount;
    m.attr("dlv_cds_column") = swi3s::kDlvCdsColumn;   // PHY3 CDS_HorizontalStart reset value
    m.attr("dlv_min_ui_samples") = DlvSampleSource::kMinUiSamples;

    m.def("edge_array_is_viewed", [](const py::array& a) { return viewable<std::uint64_t>(a); },
          py::arg("array"),
          "True when an edge source reads `array` as it is (a C-contiguous uint64 array whose "
          "memory a bytes object or checked edges own); it copies any other array.");
    m.def("edge_array_is_checked", [](const py::array& a) { return ofCheckedEdges(a); },
          py::arg("array"),
          "True when `array` is a C-contiguous run of checked edges (checked_edges), which "
          "an edge source views without checking it again.");
    m.def("checked_edges", [](py::handle obj, const std::string& name) -> py::array {
              py::array a = edgeArray(obj, name);
              if (ofCheckedEdges(a)) return a;
              auto* c = new CheckedEdges{a, static_cast<const std::uint64_t*>(a.data()),
                                         static_cast<std::size_t>(a.size())};
              py::capsule owner(c, kCheckedEdgesName, [](PyObject* cap) {
                  delete static_cast<CheckedEdges*>(PyCapsule_GetPointer(cap, kCheckedEdgesName));
              });
              py::array_t<std::uint64_t> out(
                  {static_cast<py::ssize_t>(c->n)},
                  {static_cast<py::ssize_t>(sizeof(std::uint64_t))}, c->data, owner);
              out.attr("setflags")(py::arg("write") = false);
              return std::move(out);
          }, py::arg("edges"), py::arg("name") = "edges",
          "`edges` as checked edges: a read-only uint64 array that every edge source views "
          "without checking it again. Checks it as a source does (ValueError for an array that "
          "is not one-dimensional, a negative value, one below the one before it, naming "
          "`name` and the index, or one of 2**63 or more; TypeError for another dtype); a bytes-owned uint64 array is held without a copy, any other is "
          "copied once; checked edges are returned as they are.");
    m.def("_edges_checked", []() { return sEdgesChecked.load(); },
          "Test hook: the edge elements the edge argument check has read since the module "
          "loaded.");
    m.def("_call_states", &callStatesDict,
          "Test hook: the state table, {'Class.method': 'state|state' or 'any'}.");
    m.def("_pause_test", [](const std::string& name) {
              if (name.empty()) { testpause::armed.store(-1); return; }
              const int i = testpause::index(name);
              if (i < 0) raiseWhole(PyExc_ValueError, "no pause point named '" + name + "'");
              testpause::armed.store(i);
          }, py::arg("point"),
          "Test hook: park the next call that reaches pause point `point` until "
          "_resume_test(); '' disarms.");
    m.def("_resume_test", []() { testpause::released.store(true); },
          "Test hook: release the call parked at a pause point.");
    m.def("_paused_test", []() { return testpause::parked.load(); },
          "Test hook: True while a call is parked at a pause point.");
    py::class_<ISampleSource>(m, "ISampleSource");

    py::class_<MemorySampleSource, ISampleSource>(m, "MemorySampleSource")
        .def(py::init([](std::vector<bool> levels, py::handle rate, py::handle spu) {
                 const char* fn = "MemorySampleSource";
                 return new MemorySampleSource(std::move(levels),
                                               intArg<std::uint64_t>(rate, fn, "sample_rate_hz"),
                                               intArg<std::uint32_t>(spu, fn, "samples_per_ui"));
             }),
             py::arg("levels"), py::arg("sample_rate_hz"), py::arg("samples_per_ui") = py::int_(4),
             "In-memory per-UI data-level source for tests/demos.");

    py::class_<TransitionSampleSource, ISampleSource>(m, "TransitionSampleSource")
        .def(py::init([](const py::object& clockArg, const py::object& dataArg,
                         bool initialClock, bool initialData, py::handle rateArg) {
                 const auto sampleRateHz =
                     intArg<std::uint64_t>(rateArg, "TransitionSampleSource", "sample_rate_hz");
                 // The source views the arrays edgeArray produced and holds them as its
                 // owner, so the buffers it views live exactly as long as it does.
                 py::array clockEdges = edgeArray(clockArg, "clock_edges");
                 py::array dataEdges = edgeArray(dataArg, "data_edges");
                 const std::uint64_t* clock = edgeData(clockEdges);
                 const std::uint64_t* data = edgeData(dataEdges);
                 const auto clockN = static_cast<std::size_t>(clockEdges.size());
                 const auto dataN = static_cast<std::size_t>(dataEdges.size());
                 return new TransitionSampleSource(
                     clock, clockN, data, dataN, initialClock, initialData, sampleRateHz,
                     pyOwner(py::make_tuple(std::move(clockEdges), std::move(dataEdges))));
             }),
             py::arg("clock_edges"), py::arg("data_edges"),
             py::arg("initial_clock"), py::arg("initial_data"), py::arg("sample_rate_hz"),
             "Capture-backed source: clock/data transition arrays (sample numbers; viewed "
             "without a copy when C-contiguous uint64 whose memory is a bytes object, "
             "otherwise copied once; a descending or negative value raises ValueError naming "
             "its index, and a floating-point dtype TypeError).");

    py::class_<RowLog>(m, "RowLog",
        "A DLV decode's recovered row log, each array its own read-only copy: row n opens at "
        "row_sync[n], its Column 0 is UI first_ui[n], and its column c is sampled at "
        "row_sync[n] + (c + 0.5) * ui_samples[n], rounded. ui_count is the number of UIs the "
        "source produced, numbered from 0 as the decoder numbers them.")
        .def_readonly("row_sync", &RowLog::rowSync)
        .def_readonly("first_ui", &RowLog::firstUi)
        .def_readonly("ui_samples", &RowLog::uiSamples)
        .def_readonly("ui_count", &RowLog::uiCount);
    py::class_<DlvSampleSource, ISampleSource>(m, "DlvSampleSource")
        .def(py::init([](const py::object& dpArg,
                         bool initialDp, py::handle rateArg, py::handle columnsArg,
                         double nominalUiSamples) {
                 const char* fn = "DlvSampleSource";
                 const auto sampleRateHz = intArg<std::uint64_t>(rateArg, fn, "sample_rate_hz");
                 const int initialColumns = intArg<int>(columnsArg, fn, "initial_columns");
                 if (!(std::isfinite(nominalUiSamples) && nominalUiSamples > 0.0))
                     throw py::value_error("DlvSampleSource: nominal_ui_samples must be finite "
                                           "and positive, not " + std::to_string(nominalUiSamples));
                 // DLV: one differential signal; only the DP-wire edges are needed (DN is
                 // its complement). Viewed and owned as TransitionSampleSource's arrays.
                 py::array dpEdges = edgeArray(dpArg, "dp_edges");
                 const std::uint64_t* dp = edgeData(dpEdges);
                 const auto dpN = static_cast<std::size_t>(dpEdges.size());
                 return new DlvSampleSource(
                     dp, dpN, initialDp, sampleRateHz, initialColumns, nominalUiSamples,
                     pyOwner(std::move(dpEdges)));
             }),
             py::arg("dp_edges"), py::arg("initial_dp"), py::arg("sample_rate_hz"),
             py::arg("initial_columns"), py::arg("nominal_ui_samples"),
             "PHY3 (DLV) source: recovers the bit clock from the DP-wire edges (sample "
             "numbers, read as TransitionSampleSource reads its arrays) via a virtual "
             "DLL locked to the Sync1 row edges, sampling mid-UI. initial_columns = Safe-Lock "
             "count (outside 2..32: the cold-start count); the decoder pushes NumColumns "
             "changes. nominal_ui_samples (finite and positive, else ValueError) is the UI of "
             "the initial geometry: the source holds the row period it gives and a forced or "
             "pinned count subdivides that period. The row phase is the rising edge of the "
             "first locked row period whose CDS reads the most CRC-valid commands over 8192 "
             "rows; with none the decode records a 'dlv-lock' guess. "
             "Each later bring-up (DecoderSettings.restart_points) locks the loop again at its "
             "first Row Sync, at the seeded row period over its Safe-Lock count. The loop "
             "needs at least one sample per UI and the source ends where it has fewer; where "
             "the next rising edge is more than 64 rows past the predicted Row Sync the loop "
             "relocks at that edge, or ends when none remains and the capture runs on further.")
        .def("recovered_row_syncs", [](const DlvSampleSource& s) {
                 const Shared claim(s.guard, "DlvSampleSource.recovered_row_syncs",
                                    allowed("DlvSampleSource.recovered_row_syncs"),
                                    sourceHint);
                 const auto& v = s.RecoveredRowSyncs();
                 return py::array_t<std::uint64_t>(
                     static_cast<py::ssize_t>(v.size()), v.data());
             }, "Recovered per-row Sync1 sample points (the bit-clock reference) the decode "
                "recovered, fixed when it finished — for the Raw Capture recovered-clock "
                "overlay.")
        .def("recovered_ui_samples", [](const DlvSampleSource& s) {
                 const Shared claim(s.guard, "DlvSampleSource.recovered_ui_samples",
                                    allowed("DlvSampleSource.recovered_ui_samples"),
                                    sourceHint);
                 return s.RecoveredUiSamples();
             },
             "The recovered UI period in capture samples (row period / column count) the "
             "decode recovered, fixed when it finished.")
        .def("row_log", [](const DlvSampleSource& s) {
                 const Shared claim(s.guard, "DlvSampleSource.row_log",
                                    allowed("DlvSampleSource.row_log"), sourceHint);
                 return RowLog{owned(s.RecoveredRowSyncs()), owned(s.FirstUis()),
                               owned(s.RowUiSamples()), s.UiCount()};
             }, "The row log the decode recovered, fixed when it finished (a RowLog).");

    // starts_at_cold_start: None (unset) or a bool; any other value raises TypeError.
    const auto startState = [](py::handle v) -> std::optional<bool> {
        if (v.is_none()) return std::nullopt;
        if (!PyBool_Check(v.ptr()))
            throw py::type_error("DecoderSettings.starts_at_cold_start must be True, False or "
                                 "None, not " + std::string(py::str(py::type::handle_of(v).attr("__name__"))));
        return v.ptr() == Py_True;
    };
    py::class_<DecoderSettings>(m, "DecoderSettings")
        .def(py::init([startState](py::handle startsAtColdStart) {
                 DecoderSettings s;
                 s.startsAtColdStart = startState(startsAtColdStart);
                 return s;
             }), py::kw_only(), py::arg("starts_at_cold_start") = py::none())
        .def_property("starts_at_cold_start",
                      [](const DecoderSettings& s) -> py::object {
                          if (!s.startsAtColdStart) return py::none();
                          return py::bool_(*s.startsAtColdStart);
                      },
                      [startState](DecoderSettings& s, py::handle v) {
                          s.startsAtColdStart = startState(v);
                      },
                      "Whether the bus was at a Cold Start's reset at the capture's first UI: "
                      "True for a capture that starts at reset (a bring-up, or a generator "
                      "that writes its stream from the reset), False for one that joins a "
                      "running bus. Required: Decoder.run raises ValueError while it is None. "
                      "With False, a register the capture neither writes nor reads is unknown "
                      "rather than at its reset value (see Decoder.guesses).")
        .def_property("forced_column_count", settingsGet(&DecoderSettings::forcedColumnCount),
                      settingsInt(&DecoderSettings::forcedColumnCount, "forced_column_count"))
        .def_readwrite("decode_audio", &DecoderSettings::decodeAudio)
        .def_readwrite("dlv", &DecoderSettings::dlv,
                       "PHY3 (DLV) mode: no NRZS, CDS at cds_horizontal_start, recovered clock.")
        .def_property("cds_horizontal_start", settingsGet(&DecoderSettings::cdsHorizontalStart),
                      settingsInt(&DecoderSettings::cdsHorizontalStart, "cds_horizontal_start"),
                       "DLV CDS column (CDS_HorizontalStart, e.g. 2 in Safe-Lock-4); a value "
                       "outside 1..columns-2 reads at the reset value 2. Ignored for FBCSE.")
        .def_readwrite("config_text", &DecoderSettings::configText,
                       "Takes the config CSV's text, or None.")
        .def_property("scrambler_overrides", settingsGet(&DecoderSettings::scramblerOverrides),
                      settingsList(&DecoderSettings::scramblerOverrides, "scrambler_overrides"),
                       "Per-dataport scrambler override: list of (device, dp, on) "
                       "tuples; present entries force ScramblerEn for that (device, "
                       "dp), absent ones keep the snooped/CSV value.")
        .def_property("hub_depth_overrides", settingsGet(&DecoderSettings::hubDepthOverrides),
                      settingsList(&DecoderSettings::hubDepthOverrides, "hub_depth_overrides"),
                       "Per-device hub depth: list of (device, depth 0..5) pairs. A "
                       "peripheral behind N hub levels has its response delayed by "
                       "2*N frame rows; the decoder reads its response token that "
                       "many CDS bits later. Absent devices = depth 0.")
        .def_readwrite("collect_bit_samples", &DecoderSettings::collectBitSamples,
                       "Diagnostic: collect a per-data-bit sample point (see "
                       "Decoder.bit_samples()). Off by default — it stores one "
                       "record per assembled data bit.")
        .def_property("bit_sample_start", settingsGet(&DecoderSettings::bitSampleStart),
                      settingsInt(&DecoderSettings::bitSampleStart, "bit_sample_start"),
                       "Windowed bit-sample collection: only store bit points at "
                       "capture sample >= this (0 = from the start). Keeps the bounded "
                       "collection near the region being viewed on a dense capture.")
        .def_property("register_overrides", settingsGet(&DecoderSettings::registerOverrides),
                      settingsList(&DecoderSettings::registerOverrides, "register_overrides"),
                       "What-if register overrides: list of (section_index, device, "
                       "address, value) tuples. Forced into the register model for "
                       "the matching config section only (section index from "
                       "segments()), so the same override drives the audio decode as "
                       "well as the grid + register map.")
        .def_property("forced_column_sections", settingsGet(&DecoderSettings::forcedColumnSections),
                      settingsList(&DecoderSettings::forcedColumnSections, "forced_column_sections"),
                       "Region-scoped forced column count: list of (section_index, "
                       "column_count) pairs, section index keying segments() as "
                       "register_overrides does. Pins ONE config region's bus geometry "
                       "over the snooped NumColumns and the blind column detector — for "
                       "an imported config CSV whose width the wire never carried, or a "
                       "mis-locked detector. Per-region because forcing one width over a "
                       "capture that genuinely reconfigures misframes the other regions. "
                       "Out-of-range counts (outside 2..32) are ignored.")
        .def_property("restart_points", settingsGet(&DecoderSettings::restartPoints),
                      settingsList(&DecoderSettings::restartPoints, "restart_points"),
                       "Later link bring-ups: list of (sample, column_count, cold, "
                       "inactive_from) per start sequence after a stopped clock, the first "
                       "bring-up excluded; any order, points at one sample merged. From "
                       "inactive_from (the first sample after the clock stopped; 0 = none) "
                       "to sample (the bring-up's first audio-mode clock edge) nothing is "
                       "decoded and every data port stops. At sample the decode restarts "
                       "as at the start of the capture: it re-aligns to the next rising "
                       "clock edge, frames at column_count (the Safe-Lock count, 2..32; "
                       "otherwise a Cold Start frames at the cold-start count and a Warm "
                       "Start keeps the current one), reconfigures the payload engine on "
                       "the new Column-0 phase and opens a new segment. cold (a Cold "
                       "Start) also resets the registers, stopping every data port until "
                       "configured again. A config CSV keeps its ports, and on FBCSE its "
                       "column count. With dlv the recovered clock locks again at the first "
                       "Row Sync at or after sample, at the nominal UI of column_count, and "
                       "is not run through the inactive stretch. Assign a whole list: like "
                       "every list field here, reading it returns a copy, so appending to "
                       "settings.restart_points changes nothing.")
        .def_property("resume_points", settingsGet(&DecoderSettings::resumePoints),
                      settingsList(&DecoderSettings::resumePoints, "resume_points"),
                       "Clock pauses with no bring-up after them: list of the first clock "
                       "edge after each stop. Audio mode never pauses its clock, so samples "
                       "were lost or the capture was joined there. At each the decode checks "
                       "a fresh window's Column-0 phase at the current column count: in "
                       "phase it decodes on as if nothing happened; out of phase it re-frames "
                       "there, its payload engine on the new phase, in a new segment that is "
                       "no restart (geometry and registers kept). A restart point at the same "
                       "sample wins. FBCSE only: ignored when dlv, where a pause leaves no "
                       "row edge to find the row phase from. Assign a whole list.")
        .def_property("imported_config_sections", settingsGet(&DecoderSettings::importedConfigSections),
                      settingsList(&DecoderSettings::importedConfigSections, "imported_config_sections"),
                       "Section indices (keying segments()) whose payload config is "
                       "built from their register_overrides alone, not from the snooped "
                       "registers: a config CSV imported into that region. The wire "
                       "still frames and parses its commands.")
        .def_property("ssp_row", settingsGet(&DecoderSettings::sspRow),
                      settingsInt(&DecoderSettings::sspRow, "ssp_row"),
                       "Manual Stream Sync Point: force row_in_interval==0 to this bus "
                       "row (-1 = off). A post-commit capture has no SSPA/SSCR, so ports "
                       "with interval>1 decode at an arbitrary phase (1/N rows correct); "
                       "set the row and re-decode until the audio is clean. Any row — the "
                       "phase is anchored from the start, so the whole capture decodes to "
                       "that SSP.");

    py::class_<Decoder>(m, "Decoder")
        .def(py::init<ISampleSource&, const DecoderSettings&>(),
             py::arg("source"), py::arg("settings"),
             py::keep_alive<1, 2>())   // keep the source alive while the decoder lives
        .def("run", [](Decoder& d) {
                // Both claims first, deferred: a refused claim reads no file, and a config
                // that cannot be read leaves the Decoder and its source as they were.
                Exclusive self(d.guard, "Decoder.run", allowed("Decoder.run"), State::Running,
                               State::Done, decoderHint, true);
                ISampleSource& src = d.source();
                Exclusive source(src.guard, "Decoder.run", allowed("Decoder.run.source"),
                                 State::Running, State::Consumed, sourceHint, true);
                const DecoderSettings& s = d.settings();
                if (!s.startsAtColdStart)
                    throw py::value_error("Decoder.run: starts_at_cold_start is not set: say "
                                          "whether the bus was reset at the capture's first UI");
                const std::optional<std::string> configText = s.configText;
                self.commit();
                source.commit();
                py::gil_scoped_release rel;
                testpause::point("run");
                d.run(configText);
                src.Freeze();
                source.setAfter(State::Decoded);
             },
             "Decodes the whole source once, with settings.config_text as the config CSV. "
             "While it runs, only the progress, stop and "
             "cancel members may be called; every other call raises RuntimeError. "
             "settings.starts_at_cold_start unset raises ValueError before anything is read. A source is "
             "decoded by one Decoder: running a second Decoder over it, or over a source a "
             "window read has read, raises RuntimeError, as does a second run; either is "
             "refused before a config file is read.")
        .def("commands", [](const Decoder& d) {
            const Shared claim = reading(d, "Decoder.commands");
            py::list out;
            for (const auto& c : d.commands()) out.append(commandToDict(c));
            return out;
        })
        .def("audio", [](const Decoder& d) {
            const Shared claim = reading(d, "Decoder.audio");
            py::list out;
            for (const auto& a : d.audio()) out.append(audioToDict(a));
            return out;
        })
        .def("release_audio", [](Decoder& d) {
                Exclusive claim(d.guard, "Decoder.release_audio",
                                allowed("Decoder.release_audio"), State::Running,
                                State::Released, decoderHint);
                d.releaseAudio();
             },
             "Drop the decoded audio samples and return their memory (~72 B/sample). Call "
             "AFTER copying them out with audio_columns(): every consumer downstream reads "
             "that copy, and a re-decode builds a new Decoder. Allowed once the run has "
             "finished and no audio_columns() call is in progress; otherwise raises. "
             "Irreversible for this Decoder: audio()/audio_columns() then raise rather than "
             "report no audio.")
        .def_property_readonly("audio_count", [](const Decoder& d) {
                const Shared claim = reading(d, "Decoder.audio_count");
                return d.audio().size();
             },
             "Decoded audio samples held, without copying them out (the memory watchdog "
             "sizes the column copy with it before making it).")
        .def_property_readonly("audio_capacity", [](const Decoder& d) {
                const Shared claim = reading(d, "Decoder.audio_capacity");
                return d.audio().capacity();
             },
             "Audio sample records allocated (held plus reserved), ~72 B each.")
        .def("audio_released",
             [](const Decoder& d) { return d.guard.state.load() == State::Released; },
             "True once release_audio() has dropped the samples.")
        .def("audio_columns", [](const Decoder& d) {
            const Shared claim = reading(d, "Decoder.audio_columns");
            // Columnar (struct-of-arrays) audio: the same data as audio() but as
            // NumPy arrays instead of N per-sample dicts. For dense captures (mic
            // arrays decode tens of millions of samples) building N Python dicts
            // dominates load time; typed arrays avoid that and let the Python store
            // group with NumPy.
            const auto& a = d.audio();
            const py::ssize_t n = static_cast<py::ssize_t>(a.size());
            py::array_t<std::int32_t> device(n), dp(n), channel(n), sample_size(n), flow_mode(n);
            py::array_t<std::uint32_t> value(n);
            py::array_t<std::uint64_t> index(n), start_sample(n), end_sample(n), drq_sample(n);
            py::array_t<std::int64_t> transport_row(n);
            auto* pdev = device.mutable_data();
            auto* pdp = dp.mutable_data();
            auto* pch = channel.mutable_data();
            auto* pss = sample_size.mutable_data();
            auto* pval = value.mutable_data();
            auto* pidx = index.mutable_data();
            auto* pstart = start_sample.mutable_data();
            auto* pend = end_sample.mutable_data();
            auto* pfm = flow_mode.mutable_data();
            auto* pdrq = drq_sample.mutable_data();
            auto* prow = transport_row.mutable_data();
            {
                // The fill reads the decoder's audio under the shared claim, so a
                // release_audio() on another thread is refused until it ends.
                py::gil_scoped_release rel;
                testpause::point("audio_columns.fill");
                for (py::ssize_t i = 0; i < n; ++i) {
                    const auto& r = a[static_cast<std::size_t>(i)];
                    pdev[i] = r.deviceNum;
                    pdp[i] = r.dp;
                    pch[i] = r.channel;
                    pss[i] = r.sampleSize;
                    pval[i] = static_cast<std::uint32_t>(r.value);
                    pidx[i] = r.index;
                    pstart[i] = r.startSample;
                    pend[i] = r.endSample;
                    pfm[i] = r.flowMode;
                    pdrq[i] = r.drqSample;
                    prow[i] = r.transportRow;
                }
            }
            py::dict out;
            out["device"] = device;
            out["dp"] = dp;
            out["channel"] = channel;
            out["sample_size"] = sample_size;
            out["value"] = value;
            out["index"] = index;
            out["start_sample"] = start_sample;
            out["end_sample"] = end_sample;
            out["flow_mode"] = flow_mode;
            out["drq_sample"] = drq_sample;
            out["transport_row"] = transport_row;
            return out;
        }, "Decoded audio as columnar NumPy arrays (device, dp, channel, "
           "sample_size, value, index, start_sample, end_sample, flow_mode, "
           "drq_sample, transport_row) — the fast path for large captures; equivalent "
           "data to audio() without per-sample dicts. transport_row (int64) is the bus row "
           "at which the interval that carried the sample opened (with SubRowInterval, the "
           "sample's own row), in the decode's continuous row count.")
        .def("flow_control_stats", [](const Decoder& d) {
            const Shared claim = reading(d, "Decoder.flow_control_stats");
            const auto& s = d.flowControlStats();
            py::dict out;
            out["checked"] = s.checked;
            out["fails"] = s.fails;
            out["drq_bits"] = s.drqBits;
            return out;
        }, "Flow-control DRQ<->TxPresent handshake validation (SWI3S §14.2.2 {ASW5205}): "
           "{checked, fails, drq_bits}. fails==0 means every transported sample was "
           "correctly requested and the response timing was legal.")
        .def_property_readonly("column_count", [](const Decoder& d) {
            const Shared claim = reading(d, "Decoder.column_count");
            return d.columnCount();
        })
        .def_property_readonly("row_rate_khz", [](const Decoder& d) {
            const Shared claim = reading(d, "Decoder.row_rate_khz");
            return d.rowRateKHz();
        })
        .def_property_readonly("measured_ui_rate_hz", [](const Decoder& d) {
            const Shared claim = reading(d, "Decoder.measured_ui_rate_hz");
            return d.measuredUiRateHz();
        })
        .def_property_readonly("progress_uis", &Decoder::progressUis,
            "UIs consumed so far by run() (n of N) — poll from another thread while "
            "run() is in flight (it releases the GIL) to drive a load-progress dialog.")
        .def_property_readonly("total_uis", &Decoder::totalUis,
            "Total UI count for this run: read from the source when run() starts, then "
            "refreshed every 64k UIs and at the end of run(), never below progress_uis. "
            "Exact for a forwarded-clock source; an estimate that follows the current UI "
            "period for a recovered-clock source. 0 if the source can't report one (pure "
            "streaming) — treat 0 as unknown, not done.")
        .def("request_stop", &Decoder::requestStop,
            "Ask an in-flight run() to stop (call from another thread; run() releases the "
            "GIL). It returns within 4096 UIs of reading, plus at most one detect window "
            "already read, with what it decoded so far.")
        .def_property_readonly("stopped", &Decoder::stopped,
            "True if the last run() returned early because of request_stop().")
        .def("cancel", &Decoder::cancel,
            "Cancel an in-flight run() (thread-safe: call from another thread while run() "
            "holds no GIL, or before run()). run() returns as request_stop() makes it "
            "return, and cancelled is then True; what it decoded is incomplete, for the "
            "caller to discard. A cancel before run() makes run() return without reading "
            "the source.")
        .def_property_readonly("cancelled", &Decoder::cancelled,
            "True if the last run() returned early because of cancel(). False when the "
            "run completed, including a cancel that arrived after its last poll.")
        .def_property_readonly("progress", &Decoder::progress,
            "progress_uis / total_uis in [0, 1], or 0.0 if total_uis is unknown (0).")
        .def("segments", [](const Decoder& d) {
            const Shared claim = reading(d, "Decoder.segments");
            py::list out;
            for (const auto& s : d.segments()) {
                py::dict e;
                e["start_ui"] = s.startUi;
                e["start_sample"] = s.startSample;
                e["column_count"] = s.columnCount;
                e["row_base"] = s.rowBase;
                e["restart"] = s.restart;
                e["cold_start"] = s.coldStart;
                e["cds_column"] = s.cdsColumn;
                e["config_source"] = s.configSource == ConfigSource::WholeCsv  ? "whole"
                                   : s.configSource == ConfigSource::RegionCsv ? "region"
                                                                               : "wire";
                out.append(e);
            }
            return out;
        }, "Decode segments (one per column count, PHY3 CDS column or link restart): "
           "each has start_ui (the UI of its first CDS bit), start_sample, column_count, "
           "row_base (cumulative bus row at the segment start), restart (opened by a "
           "later link bring-up, see restart_points), cold_start (that bring-up was a "
           "Cold Start), cds_column (0 for FBCSE; the PHY3 CDS_HorizontalStart in "
           "effect) and config_source, where its data ports come from: 'wire' (the "
           "capture's commits), 'whole' (the run's config CSV, in a segment framed at its "
           "NumColumns) or 'region' (a config CSV imported for it, imported_config_sections, "
           "which outranks the whole one). Bus rows are continuous across segments.")
        .def("bit_samples", [](const Decoder& d) {
            const Shared claim = reading(d, "Decoder.bit_samples");
            // Per-data-bit sample points (columnar), populated only when
            // settings.collect_bit_samples was set. Keys: sample, device, dp,
            // channel, is_start (MSB / start of a sample interval).
            const auto& b = d.bitSamples();
            const py::ssize_t n = static_cast<py::ssize_t>(b.size());
            py::array_t<std::uint64_t> sample(n);
            py::array_t<std::int32_t> device(n), dp(n), channel(n);
            py::array_t<std::uint8_t> is_start(n);
            auto* ps = sample.mutable_data();
            auto* pdev = device.mutable_data();
            auto* pdp = dp.mutable_data();
            auto* pch = channel.mutable_data();
            auto* pst = is_start.mutable_data();
            {
                py::gil_scoped_release rel;
                testpause::point("bit_samples.fill");
                for (py::ssize_t i = 0; i < n; ++i) {
                    const auto& r = b[static_cast<std::size_t>(i)];
                    ps[i] = r.sample;
                    pdev[i] = r.deviceNum;
                    pdp[i] = r.dp;
                    pch[i] = r.channel;
                    pst[i] = r.isStart ? 1 : 0;
                }
            }
            py::dict out;
            out["sample"] = sample;
            out["device"] = device;
            out["dp"] = dp;
            out["channel"] = channel;
            out["is_start"] = is_start;
            return out;
        }, "Per-data-bit sample points (needs settings.collect_bit_samples): "
           "columnar sample/device/dp/channel/is_start.")
        .def("bit_samples_window", [](Decoder& d, py::handle startArg, py::handle endArg) {
            const auto startUi = intArg<std::uint64_t>(startArg, "bit_samples_window", "start_ui");
            const auto endUi = intArg<std::uint64_t>(endArg, "bit_samples_window", "end_ui");
            const Shared claim = reading(d, "Decoder.bit_samples_window");
            const Exclusive source = windowClaim(d.source(), "Decoder.bit_samples_window.source");
            // Windowed per-data-bit sample points for source-UI range [start_ui, end_ui]
            // WITHOUT re-decoding the whole capture (restores the nearest transport
            // checkpoint recorded during run() and ticks the schedule forward). Same
            // columnar shape as bit_samples(); the Raw Capture overlay calls this on
            // demand per visible window instead of a full re-decode.
            std::vector<BitSample> b;
            {
                py::gil_scoped_release rel;
                testpause::point("window.replay");
                b = d.bitSamplesInWindow(startUi, endUi);
            }
            const py::ssize_t n = static_cast<py::ssize_t>(b.size());
            py::array_t<std::uint64_t> sample(n);
            py::array_t<std::int32_t> device(n), dp(n), channel(n);
            py::array_t<std::uint8_t> is_start(n);
            auto* ps = sample.mutable_data();
            auto* pdev = device.mutable_data();
            auto* pdp = dp.mutable_data();
            auto* pch = channel.mutable_data();
            auto* pst = is_start.mutable_data();
            {
                // Fill the raw array buffers with the GIL released (no Python touched),
                // matching bit_samples() — the arrays are already allocated above.
                py::gil_scoped_release rel;
                for (py::ssize_t i = 0; i < n; ++i) {
                    const auto& r = b[static_cast<std::size_t>(i)];
                    ps[i] = r.sample;
                    pdev[i] = r.deviceNum;
                    pdp[i] = r.dp;
                    pch[i] = r.channel;
                    pst[i] = r.isStart ? 1 : 0;
                }
            }
            py::dict out;
            out["sample"] = sample;
            out["device"] = device;
            out["dp"] = dp;
            out["channel"] = channel;
            out["is_start"] = is_start;
            return out;
        }, py::arg("start_ui"), py::arg("end_ui"),
           "The full decode's data-bit sample points whose UI lies in [start_ui, end_ui], "
           "both inclusive, without a full re-decode: columnar "
           "sample/device/dp/channel/is_start. The window may start anywhere, before the "
           "first configured port or where every port is disabled. One window "
           "read at a time (a concurrent one raises); it changes nothing the source or its "
           "Decoder reports. Needs a "
           "seekable source and settings.decode_audio (else empty); a window starting past "
           "the capture's last UI is empty. This is the on-demand "
           "path the Raw Capture 'Port Samples' overlay uses per visible window.")
        .def("checkpoint_descramblers", [](const Decoder& d) {
            const Shared claim = reading(d, "Decoder.checkpoint_descramblers");
            py::list out;
            for (const auto& [ui, ports] : d.checkpointDescramblers()) {
                py::list pl;
                for (const auto& p : ports) {
                    py::list channels;
                    for (const CDescrambler& c : p.channels)
                        channels.append(py::make_tuple(c.Q(), c.NoToggleState()));
                    py::dict e;
                    e["device"] = p.deviceNum;
                    e["dp"] = p.dpIndex;
                    e["channels"] = channels;
                    e["fcp"] = py::make_tuple(p.fcp.Q(), p.fcp.NoToggleState());
                    pl.append(e);
                }
                py::dict cp;
                cp["ui"] = ui;
                cp["ports"] = pl;
                out.append(cp);
            }
            return out;
        }, "Diagnostic: per transport checkpoint recorded during run() (needs "
           "settings.decode_audio), {'ui', 'ports'}: each port of the engine a windowed "
           "re-decode restores from it, {'device', 'dp', 'channels': 16 (q, nt), 'fcp': "
           "(q, nt)}, q the descrambler's LFSR register Q8..Q0 and nt its No-Toggle state.")
        .def("grid_cells", [](const Decoder& d, py::handle rowsArg) {
            const int rows = intArg<int>(rowsArg, "grid_cells", "rows");
            const Shared claim = reading(d, "Decoder.grid_cells");
            py::list out;
            for (const auto& c : d.gridLayout(rows)) out.append(gridCellToDict(c));
            return out;
        }, py::arg("rows") = py::int_(32), "2D bus-grid layout for the final config.")
        .def("row_sync_samples", [](const Decoder& d) {
            const Shared claim = reading(d, "Decoder.row_sync_samples");
            const auto& v = d.rowSyncSamples();
            return py::array_t<std::uint64_t>(
                static_cast<py::ssize_t>(v.size()), v.data());
        }, "DLV Row Sync Point samples (each Column-0 UI's sample), from the decoder's "
           "own framing — the authoritative row boundaries for the recovered-clock RSP "
           "marks. Empty for FBCSE.")
        .def("guesses", [](const Decoder& d) {
            const Shared claim = reading(d, "Decoder.guesses");
            py::list out;
            for (const auto& g : d.guesses()) {
                py::dict e;
                e["site"] = g.site;
                e["sample"] = g.sample;
                e["basis"] = g.basis;
                e["what"] = g.what;
                py::dict values;
                for (const auto& [k, v] : g.values) values[py::str(k)] = v;
                e["values"] = values;
                out.append(e);
            }
            return out;
        }, "Each decision the decode took without evidence in the capture, as {site, sample, "
           "basis, what, values}, in the order taken. The sites, what each field holds, and "
           "which are recorded without decode_audio are listed at Decoder::Guess in "
           "native/swi3score/Decoder.h.")
        .def("audio_sample_rates", [](const Decoder& d) {
            const Shared claim = reading(d, "Decoder.audio_sample_rates");
            py::dict out;
            for (const auto& t : d.audioSampleRates())
                out[py::make_tuple(std::get<0>(t), std::get<1>(t))] = std::get<2>(t);
            return out;
        }, "Per-dataport audio sample rate in Hz, keyed by (device, dp).")
        .def("config_registers", [](const Decoder& d) {
            const Shared claim = reading(d, "Decoder.config_registers");
            py::list out;
            for (const auto& t : d.configRegisters())
                out.append(py::make_tuple(std::get<0>(t), std::get<1>(t), std::get<2>(t)));
            return out;
        }, "The decoder's effective config as (device, address, value) register "
           "writes — the comparison baseline (complete even for cold-start configs).")
        .def("committed_registers", [](const Decoder& d) {
            const Shared claim = reading(d, "Decoder.committed_registers");
            py::list out;
            for (const auto& t : d.committedRegisters())
                out.append(py::make_tuple(std::get<0>(t), std::get<1>(t), std::get<2>(t)));
            return out;
        }, "The decode authority's final committed (_CURR) register state as "
           "(device, address, value) tuples — the ground truth for parity-checking "
           "the display register model so the two can't silently diverge.")
        .def("config_dataports", [](const Decoder& d) {
            const Shared claim = reading(d, "Decoder.config_dataports");
            // The decoded (final) config as visualizer-CSV-ready fields, so the app can
            // export the analyzer's bus grid as a visualizer settings CSV.
            return configToDict(d.config());
        }, "Decoded config as visualizer-CSV fields: interface params + per-DP dicts.");

    m.attr("SLOT_NAMES") = py::make_tuple("Empty", "Data", "TxPresent",
                                          "Guard0", "Guard1", "Tail", "Drq");
    m.attr("SYMBOL_KINDS") = py::make_tuple("Invalid", "Comma", "RobustToken",
                                            "Dcode", "Kcode", "NoResponse");

    m.def("decode_symbols", [](ISampleSource& src, py::handle columnCountArg,
                               py::handle maxSymbolsArg, py::handle startUiArg,
                               py::handle rowOriginUiArg, py::handle rowBaseArg,
                               py::handle endUiArg, bool dlv, py::handle cdsColumnArg,
                               py::handle hubDepthsArg) {
        const char* fn = "decode_symbols";
        const int columnCount = intArg<int>(columnCountArg, fn, "column_count");
        const int maxSymbols = intArg<int>(maxSymbolsArg, fn, "max_symbols");
        const auto startUi = intArg<std::uint64_t>(startUiArg, fn, "start_ui");
        const auto rowOriginUi = intArg<std::uint64_t>(rowOriginUiArg, fn, "row_origin_ui");
        const std::int64_t rowBase = intArg<std::int64_t>(rowBaseArg, fn, "row_base");
        const auto endUi = intArg<std::uint64_t>(endUiArg, fn, "end_ui");
        const int cdsColumn = intArg<int>(cdsColumnArg, fn, "cds_column");
        const std::vector<int> hubDepths = listArg<int>(hubDepthsArg, fn, "hub_depths");
        const Exclusive claim = windowClaim(src, "decode_symbols");
        py::list out;
        for (const auto& s : decodeSymbols(src, columnCount, maxSymbols, startUi,
                                           rowOriginUi, rowBase, endUi, dlv, cdsColumn,
                                           hubDepths)) {
            py::dict d;
            d["start_sample"] = s.startSample;
            d["end_sample"] = s.endSample;
            d["row"] = s.row;
            d["raw"] = s.raw;
            d["kind"] = s.kind;
            d["value"] = s.value;
            d["aligned"] = s.aligned;
            out.append(d);
        }
        return out;
    }, py::arg("source"), py::arg("column_count"), py::arg("max_symbols") = py::int_(0),
       py::arg("start_ui") = py::int_(0),
       py::arg("row_origin_ui") = py::reinterpret_steal<py::object>(PyLong_FromUnsignedLongLong(~0ull)),
       py::arg("row_base") = py::int_(0), py::arg("end_ui") = py::int_(0),
       py::arg("dlv") = false, py::arg("cds_column") = py::int_(swi3s::kCdsColumn),
       py::arg("hub_depths") = py::list(),
       "Re-decode the CDS into classified 8b/10b symbols (optionally windowed). "
       "Pass row_origin_ui + row_base (a segment's Column-0 UI and cumulative row) "
       "to make symbol rows match the streaming decoder across segments. end_ui "
       "caps the decode at a segment boundary so it can't cross into a region with "
       "a different column width (0 = no cap). dlv=True reads the CDS as a plain-NRZ "
       "bit at cds_column (Column 2 for DLV) instead of NRZS at Column 0 — pass a "
       "DlvSampleSource as the source for the recovered-clock, mid-UI sampling. "
       "hub_depths (Device i's depth at index i) frames the symbols as the decode does: "
       "the 2*depth gap bits before a delayed device's response token are skipped. A "
       "source read here is not decoded by a Decoder afterwards (its run raises); one "
       "window read at a time (a concurrent one raises).");

    m.def("grid_from_registers", [](py::handle writesArg,
                                    py::handle fallbackArg, py::handle rowsArg,
                                    py::handle forceArg, bool dlv, py::handle cdsArg) {
        const char* fn = "grid_from_registers";
        const auto writes = listArg<std::tuple<int, std::uint32_t, int>>(writesArg, fn, "writes");
        const int fallbackColumns = intArg<int>(fallbackArg, fn, "fallback_columns");
        const int rows = intArg<int>(rowsArg, fn, "rows");
        const int forceColumns = intArg<int>(forceArg, fn, "force_columns");
        const int cdsHorizontalStart = intArg<int>(cdsArg, fn, "cds_horizontal_start");
        std::vector<std::tuple<int, std::uint32_t, std::uint8_t>> w;
        w.reserve(writes.size());
        for (const auto& t : writes)
            w.emplace_back(std::get<0>(t), std::get<1>(t),
                           static_cast<std::uint8_t>(std::get<2>(t) & 0xFF));
        py::list out;
        for (const auto& c : gridFromRegisters(w, fallbackColumns, rows, forceColumns,
                                               dlv, cdsHorizontalStart))
            out.append(gridCellToDict(c));
        return out;
    }, py::arg("writes"), py::arg("fallback_columns") = py::int_(4),
       py::arg("rows") = py::int_(32), py::arg("force_columns") = py::int_(0),
       py::arg("dlv") = false, py::arg("cds_horizontal_start") = py::int_(0),
       "What-if grid layout from (device, address, value) register writes. "
       "force_columns (>=2) overrides the register-derived column count — e.g. to "
       "draw an earlier cold-start segment's physical width. dlv=true lays out the "
       "PHY3 (DLV) framing: CDS at cds_horizontal_start, S1 at Column 0, S0 last. "
       "Every grid_* layout holds rows to max_grid_rows and the column count to "
       "min_column_count..max_column_count.");

    py::class_<CRegisterModel>(m, "ReplayCheckpoint")
        .def(py::init([](const std::vector<py::dict>& cmds) {
                 return modelFromCommands(toCommandReplay(cmds));
             }), py::arg("commands"),
             "The register model after replaying write/commit command dicts (the keys "
             "grid_from_commands reads). Passed as grid_from_commands(base=...), the "
             "commands given there replay on a copy of it, which lays out the same grid as "
             "replaying this checkpoint's commands followed by them.");

    m.def("grid_from_commands", [](const std::vector<py::dict>& cmds, py::handle rowsArg,
                                   py::handle forceArg, py::handle overridesArg,
                                   bool dlv, py::handle cdsArg, const CRegisterModel* base) {
        const char* fn = "grid_from_commands";
        const auto overrides = listArg<std::tuple<int, std::uint32_t, int>>(
            overridesArg, fn, "register_overrides");
        const int rows = intArg<int>(rowsArg, fn, "rows");
        const int forceColumns = intArg<int>(forceArg, fn, "force_columns");
        const int cdsHorizontalStart = intArg<int>(cdsArg, fn, "cds_horizontal_start");
        const std::vector<CommandReplay> replay = toCommandReplay(cmds);
        py::list out;
        for (const auto& c : gridFromCommands(replay, rows, forceColumns, overrides,
                                              dlv, cdsHorizontalStart, base))
            out.append(gridCellToDict(c));
        return out;
    }, py::arg("commands"), py::arg("rows") = py::int_(32), py::arg("force_columns") = py::int_(0),
       py::arg("register_overrides") = py::list(),
       py::arg("dlv") = false, py::arg("cds_horizontal_start") = py::int_(0),
       py::arg("base") = static_cast<const CRegisterModel*>(nullptr),
       "As-of-cursor grid: replay decoded write/commit command dicts (keys "
       "is_write, is_commit, commit_confirmed, device_mask, address, data, "
       "group_mask) through the real register model, honouring dual-ranked _NEXT "
       "staging (a _NEXT write takes effect only on a confirmed commit of its "
       "group). force_columns (>=2) overrides the derived width. register_overrides "
       "= (device, address, value) what-if forces folded in after the replay "
       "(already filtered to the cursor's config section by the caller). dlv=true "
       "lays out PHY3 (DLV) framing: CDS at cds_horizontal_start, S1 at Column 0, "
       "S0 at the last column. base (a ReplayCheckpoint, or None) is the register model "
       "the commands replay on: the checkpoint's commands, then these.");

    m.def("config_from_commands", [](const std::vector<py::dict>& cmds, py::handle forceArg,
                                     py::handle overridesArg) {
        const int forceColumns = intArg<int>(forceArg, "config_from_commands", "force_columns");
        const auto overrides = listArg<std::tuple<int, std::uint32_t, int>>(
            overridesArg, "config_from_commands", "register_overrides");
        return configToDict(configFromCommands(toCommandReplay(cmds), forceColumns, overrides));
    }, py::arg("commands"), py::arg("force_columns") = py::int_(0),
       py::arg("register_overrides") = py::list(),
       "As-of-cursor CONFIG (same replay + force_columns + overrides as "
       "grid_from_commands, minus the layout) as visualizer-CSV fields — so Save "
       "Visualizer Config can export the geometry in effect at the cursor's segment "
       "rather than always the final operational config.");

    m.def("registers_from_commands", [](const std::vector<py::dict>& cmds,
                                        py::handle overridesArg, py::handle startArg) {
        const char* fn = "registers_from_commands";
        const auto overrides = listArg<std::tuple<int, std::uint32_t, int>>(
            overridesArg, fn, "register_overrides");
        const auto start = listArg<RegisterSnapshot::value_type>(startArg, fn, "start");
        py::list out;
        for (const auto& t : registersFromCommands(toCommandReplay(cmds), overrides, start))
            out.append(py::make_tuple(std::get<0>(t), std::get<1>(t), std::get<2>(t),
                                      std::get<3>(t), std::get<4>(t), std::get<5>(t),
                                      std::get<6>(t), std::get<7>(t)));
        return out;
    }, py::arg("commands"),
       py::arg("register_overrides") = py::list(),
       py::arg("start") = py::list(),
       "As-of-cursor register state from the SAME replay + override fold as "
       "grid_from_commands, PLUS bus reads overlaid: list of (device, address, cur, "
       "has_cur, cur_src, next, has_next, next_src). *_src is provenance (1 written, "
       "2 read). Reads (is_read command dicts) reveal live values in the register map "
       "without perturbing the grid/audio config. NEXT display = next if has_next else "
       "cur; CURR = cur. The register map's value + provenance source, so register map "
       "/ grid / audio share one decode authority. `start`, when not empty, is a list this "
       "function returned for a replay WITHOUT overrides: the replay continues from that "
       "state, so a prefix's result plus the remaining commands equals the whole replay.");

    m.def("sosfilt", [](py::array_t<double, py::array::c_style | py::array::forcecast> sos,
                        py::array_t<double, py::array::c_style | py::array::forcecast> x,
                        py::array_t<double, py::array::c_style | py::array::forcecast> zi) {
        if (sos.ndim() != 2 || sos.shape(1) != 6)
            throw std::invalid_argument("sos must have shape (n_sections, 6)");
        const auto nSec = static_cast<std::size_t>(sos.shape(0));
        if (zi.ndim() != 2 || static_cast<std::size_t>(zi.shape(0)) != nSec || zi.shape(1) != 2)
            throw std::invalid_argument("zi must have shape (n_sections, 2)");
        if (x.ndim() != 1)
            throw std::invalid_argument("x must be one-dimensional");
        const double* c = sos.data();
        for (std::size_t s = 0; s < nSec; ++s)
            if (c[6 * s + 3] != 1.0)
                throw std::invalid_argument("each section's a0 must be 1");
        const auto n = static_cast<std::size_t>(x.shape(0));
        py::array_t<double> y(n);
        py::array_t<double> zf({static_cast<py::ssize_t>(nSec), static_cast<py::ssize_t>(2)});
        std::copy(zi.data(), zi.data() + 2 * nSec, zf.mutable_data());
        {
            py::gil_scoped_release rel;
            SosFilter(c, nSec, x.data(), y.mutable_data(), n, zf.mutable_data());
        }
        return py::make_tuple(y, zf);
    }, py::arg("sos"), py::arg("x"), py::arg("zi"),
       "Second-order-section IIR cascade (transposed direct form II, as scipy.signal.sosfilt).\n"
       "Returns (y, zf): the filtered signal and each section's final state.");

    py::class_<ConfigRead>(m, "ConfigRead",
                           "A config CSV read by the core: fields (as config_from_csv), "
                           "column_count (the count the decode frames the config at: "
                           "NumColumns + 1 clamped to min_column_count..max_column_count), cells "
                           "(line, key, column, raw, value, status) for every cell of every "
                           "known row, and warnings (as csv_warnings). status is 'as_written', "
                           "'blank', 'not_a_number' or 'out_of_domain'.")
        .def_readonly("fields", &ConfigRead::fields)
        .def_readonly("column_count", &ConfigRead::columnCount)
        .def_readonly("cells", &ConfigRead::cells)
        .def_readonly("warnings", &ConfigRead::warnings);

    m.def("read_config", [](const std::string& text) {
        SwI3sConfig cfg;
        cfg.LoadCsvText(text);
        return readConfig(cfg);
    }, py::arg("text"), "Takes the config CSV's text and returns its ConfigRead.");

    m.def("grid_from_config", [](const std::string& text, py::handle rowsArg) {
        const int rows = intArg<int>(rowsArg, "grid_from_config", "rows");
        py::list out;
        for (const auto& c : gridFromCsvText(text, rows)) out.append(gridCellToDict(c));
        return out;
    }, py::arg("text"), py::arg("rows") = py::int_(32),
       "Takes the config CSV's text: the grid layout of the expected config.");

    m.def("registers_from_config", [](const std::string& text) {
        return registerWrites(registersFromCsvText(text));
    }, py::arg("text"),
       "Takes the config CSV's text: the per-device register writes (device, address, value) "
       "encoding it, the expected registers for the register-view comparison.");

    m.def("pattern_period", [](const std::string& text, py::handle capArg) {
        const long long cap = intArg<long long>(capArg, "pattern_period", "cap");
        SwI3sConfig cfg;
        cfg.LoadCsvText(text);
        return cfg.patternPeriod(cap);
    }, py::arg("text"), py::arg("cap"),
       "Takes the config CSV's text: the LCM of the transport pattern periods, in Rows, of its "
       "enabled ports that carry a channel ((Interval + 1), times SkippingDenominator for a "
       "skipping port), as the manual SSP row is reduced by; 1 when there is none. An LCM "
       "above cap returns cap.");

    py::dict demoDomains;
    defDemo(m, demoDomains, "make_demo_levels", &MakeDemoLevels,
            {num("audio_samples_per_channel", 0, kMaxDemoSamplesPerChannel, py::int_(32))},
            "Synthetic PHY2 stream: two commits (2 -> 8 -> 16 columns) configuring four mono "
            "ports: two 16-bit PCM (DP0 carrying 44.1 kHz by skipping, DP1) and two 1-bit PDM "
            "(DP2, DP3), with DP1 and DP3 scrambled.");
    defDemo(m, demoDomains, "make_column_change_levels", &MakeColumnChangeLevels,
            {num("from_columns", 2, 32, py::int_(2)),
            num("to_columns", 2, 32, py::int_(16)),
            num("rows_before", 0, kMaxDemoSamplesPerChannel, py::int_(6000)),
            num("rows_after", 0, kMaxDemoSamplesPerChannel, py::int_(12000))},
            "Test fixture (PHY2): Pings at `from_columns` columns for `rows_before` rows, then a "
            "NumColumns write and an SSCR to `to_columns` that also enables one unscrambled "
            "16-bit PCM port (dp0, sample n = sine_sample(0, n, 15)), a second SSCR writing "
            "nothing halfway through the `rows_after` rows at the new count. An odd "
            "from_columns or to_columns raises ValueError: PHY1 and PHY2 frame an even "
            "ColumnCount only.");
    defDemo(m, demoDomains, "make_running_join_levels", &MakeRunningJoinLevels,
            {num("width", 1, 32, py::int_(16)),
            num("flow_mode", 0, 3, py::int_(0)),
            num("flow_control_delay", 0, 1, py::int_(0)),
            num("samples_per_channel", 0, kMaxDemoSamplesPerChannel, py::int_(32))},
            "Test fixture for a join: one scrambled `width`-bit PCM port in `flow_mode` (0 "
            "Normal, 1 TX_CONTROLLED, 2 RX_CONTROLLED, 3 ASYNC) running from row 0 on a "
            "16-column bus, its setup written and re-committed by an SSCR after "
            "`samples_per_channel` intervals, the wire's port carrying on unchanged. Sample "
            "n is sine_at(1000, 48000, n, width - 1).");
    defDemo(m, demoDomains, "make_demo_levels_flow_control", &MakeDemoLevelsFlowControl,
            {num("audio_samples_per_channel", 0, kMaxDemoSamplesPerChannel, py::int_(32)),
            opt("fcp_scrambled", py::bool_(false))},
            "Synthetic PHY2 flow-control stream: four peripheral data ports (one per flow "
            "mode — NORMAL/TX_CONTROLLED/RX_CONTROLLED/ASYNC) on four devices, with 0/1 "
            "interval of transport jitter gated by TX_PRESENT (decodes bit-exact to a uniform "
            "48 ksps stream). fcp_scrambled writes FCP_ScramblerEn = 1 and scrambles every "
            "DRQ bit with its port's LFSR.");
    defDemo(m, demoDomains, "make_demo_levels_phy1", &MakeDemoLevelsPhy1,
            {num("audio_samples_per_channel", 0, kMaxDemoSamplesPerChannel, py::int_(32))},
            "Synthetic PHY1 (slow FBCSE) stream: a constant 4-column geometry with two 16-bit "
            "PCM ports (interleaved, DP1 scrambled) + one PDM port; a mid-capture commit "
            "REPOSITIONS the ports (config_1 -> config_2) without changing the column count.");
    defDemo(m, demoDomains, "make_demo_levels_phy3", &demoLevelsPhy3,
            {num("audio_samples_per_channel", 0, kMaxDemoSamplesPerChannel, py::int_(32)),
            num("cds_column", 1, 14, py::int_(2))},
            "Synthetic PHY3 (DLV) stream: {'levels': per-UI logical differential levels "
            "(Sync1/CDS/payload/Sync0 framing), 'row_columns': each row's column count}. "
            "Safe-Lock-4 then a commit to 16 columns, same audio as make_demo_levels. "
            "row_columns lets build_dlv_capture_from_levels place edges at a constant row "
            "period so the UI/bit-clock rate rises at the commit (4 -> 16 columns). A "
            "cds_column other than 2 is programmed with the 16-column config and moves the "
            "CDS there at that commit. cds_column must lie off the data-port columns 4..9, "
            "else ValueError.");
    defDemo(m, demoDomains, "make_skipping_levels", &MakeSkippingLevels,
            {num("samples_per_channel", 0, kMaxDemoSamplesPerChannel, py::int_(200)),
            num("numerator", 0, kMaxRegisterField12, py::int_(13)),
            num("denominator", 0, kMaxRegisterField12, py::int_(160)),
            opt("misaligned_sspa", py::bool_(false)),
            num("sspa_row_delay", 0, 255, py::int_(14))},
            "Synthetic PHY2 stream exercising Payload Interval Skipping: one unscrambled "
            "16-bit PCM source port (Interval = 32 Rows) carrying a RAMP, transporting "
            "(denominator - numerator) of every denominator intervals and leaving the rest "
            "idle, with periodic SSPAs on the pattern period. Sample n has value n, so a "
            "decode that skips the wrong interval no longer counts up. misaligned_sspa puts "
            "the SSPAs one Interval off the pattern boundary (an unexpected SSP). A numerator "
            "at or above the denominator skips every interval (no samples); a denominator of "
            "0 is written as 0, which reads as the reset value 1. Each SSPA carries "
            "sspa_row_delay as its Row_Delay byte, placed where 14 puts its SSP. Raises "
            "ValueError for a ratio whose samples_per_channel * denominator / (denominator - "
            "numerator) intervals exceed 4 * max_demo_samples.");
    defDemo(m, demoDomains, "make_dscr_disable_levels", &MakeDscrDisableLevels,
            {num("samples_per_channel", 12, kMaxDemoSamplesPerChannel, py::int_(32)),
            opt("disable_all", py::bool_(false))},
            "Test fixture: two 16-bit PCM ports; a DSCR disables dp1 (or both, disable_all) "
            "mid-stream. Raises ValueError when samples_per_channel is too small to place the "
            "DSCR before its commit point.");
    defDemo(m, demoDomains, "make_dscr_enable_levels", &MakeDscrEnableLevels,
            {num("samples_per_channel", 14, kMaxDemoSamplesPerChannel, py::int_(32)),
            opt("enable_channel", py::bool_(false)),
            num("dscr_row_delay", 0, 255, py::int_(14)),
            num("sscr_row_delay", 0, 255, py::int_(14))},
            "Test fixture: one 16-bit PCM port; a DSCR enables a second port (or, with "
            "enable_channel, a second channel on the running port) mid-stream. The DSCR "
            "carries dscr_row_delay and the SSCR sscr_row_delay as its Row_Delay byte; the "
            "bus applies each config where 14 puts it. Raises ValueError when "
            "samples_per_channel is too small to place the DSCR before its commit point (the "
            "smallest is 17 with the default arguments, 14 with enable_channel).");
    defDemo(m, demoDomains, "make_dscr_channel_set_levels", &MakeDscrChannelSetLevels,
            {num("samples_per_channel", 13, kMaxDemoSamplesPerChannel, py::int_(32)),
            num("from_mask", 0, 7, py::int_(3)),
            num("to_mask", 0, 7, py::int_(1)),
            num("row_in_interval", 0, 63, py::int_(0))},
            "Test fixture: one scrambled 16-bit PCM port with channels from_mask (0 reads as "
            "channel 0); a DSCR commits to_mask, its commit point row_in_interval rows into "
            "an interval. Raises ValueError when samples_per_channel is too small to place "
            "the DSCR before its commit point (the smallest is 14 with the default arguments, "
            "13 with a row_in_interval of 31).");
    defDemo(m, demoDomains, "make_channel_reseed_levels", &MakeChannelReseedLevels,
            {num("samples_per_phase", 0, kMaxDemoSamplesPerChannel, py::int_(32))},
            "Test fixture: one scrambled two-channel PCM port in seven phases; channel 1 is "
            "enabled, disabled and re-enabled across SSCRs, then disabled and re-enabled by "
            "DSCRs, while channel 0 runs throughout; then single-ranked 0x0B writes clear and "
            "set ScramblerEn. A channel's scrambler is seeded when the channel is enabled or "
            "ScramblerEn turns on.");
    defDemo(m, demoDomains, "make_fcp_reseed_levels", &MakeFcpReseedLevels,
            {num("intervals_per_phase", 0, kMaxDemoSamplesPerChannel, py::int_(96)),
            opt("generator_seed", py::str("enable"))},
            "Test fixture: one RX_CONTROLLED port with a scrambled FCP across an SSCR, a "
            "DSCR, and single-ranked 0x0E writes that remove and re-enable the FCP, then "
            "clear and set FCP_ScramblerEn. generator_seed ('enable', 'sscr', 'dscr', "
            "'interval', 'resume', 'continue') says where the wire's DRQ scrambler is seeded; "
            "'enable' seeds it at each FCP enable and where FCP_ScramblerEn turns on.");
    defDemo(m, demoDomains, "make_fcp_move_levels", &MakeFcpMoveLevels,
            {num("intervals_per_phase", 64, kMaxDemoSamplesPerChannel, py::int_(96)),
            opt("dscr", py::bool_(false)),
            num("fcp_h_start", 1, 15, py::int_(13)),
            num("fcp_offset", 0, 15, py::int_(12)),
            num("flow_control_delay", 0, 1, py::int_(0)),
            opt("scrambled", py::bool_(false)),
            num("fcp_bit_width", 0, 3, py::int_(0)),
            opt("reenable", py::bool_(false)),
            num("commit_row_offset", 0, 15, py::int_(0)),
            num("columns_after", 16, 32, py::int_(16)),
            num("skipping_numerator", 0, kMaxRegisterField12 - 1, py::int_(0)),
            num("skipping_denominator", 1, kMaxRegisterField12, py::int_(1))},
            "Test fixture: one RX_CONTROLLED port (data from Row 2) with its DRQ at Column "
            "11, Row 12 and FlowControlDelay flow_control_delay (0 or 1); an SSCR (or a DSCR "
            "when dscr) then commits FCP_HorizontalStart fcp_h_start, FCP_Offset fcp_offset "
            "and FCP_BitWidth fcp_bit_width (0..3) alone, and the DRQ is sent at the new cell "
            "from the commit point. TX_PRESENT follows the DRQ history from the port's "
            "enable, across the commit. With reenable the second commit disables the port and "
            "a third enables it again with the new placement, where its DRQ history starts "
            "again. scrambled sets ScramblerEn: TX_PRESENT and the data bits pass through "
            "channel 0's LFSR. commit_row_offset (0..15, an SSCR without reenable) lands the "
            "second commit that many rows past the interval boundary, where the DRQ history "
            "starts again; columns_after (16 or 32, 16 with reenable) is the column count the "
            "second commit also commits. Raises ValueError for an intervals_per_phase too "
            "small to place the commit (the smallest is 65 with the default arguments, 64 "
            "with a commit_row_offset of 6 or more, 75 with reenable or columns_after 32), a "
            "DRQ whose fcp_bit_width + 1 UIs leave Column 15 or reach Columns 2..14 of Rows "
            "2..4, a commit_row_offset other than 0 with dscr or reenable, or a columns_after "
            "other than 16 or 32. skipping_numerator over skipping_denominator sets the "
            "port's Payload Interval Skipping from the first commit: a skipped interval "
            "carries no transport and no DRQ. Raises ValueError for a numerator at or above "
            "the denominator, or an intervals_per_phase that is not a multiple of the "
            "denominator.");
    defDemo(m, demoDomains, "make_fcp_guard_tail_levels", &MakeFcpGuardTailLevels,
            {num("intervals_per_phase", 86, kMaxDemoSamplesPerChannel, py::int_(96)),
            opt("dscr", py::bool_(false)),
            num("fcp_h_start", 1, 15, py::int_(8)),
            num("fcp_offset", 0, 15, py::int_(12)),
            num("fcp_bit_width", 0, 3, py::int_(0)),
            num("fcp_tail_width", 0, 3, py::int_(0)),
            opt("fcp_guard_enable", py::bool_(false)),
            opt("fcp_guard_polarity", py::bool_(false)),
            opt("async_mode", py::bool_(false)),
            opt("first_guard_enable", py::bool_(false)),
            opt("first_guard_polarity", py::bool_(false))},
            "Test fixture: one RX_CONTROLLED (ASYNC when async_mode) sink port (data from Row "
            "2) whose source DRQ sits at Column 11, Row 12 with no tail and its guard set by "
            "first_guard_enable and first_guard_polarity (off by default); an SSCR (or a DSCR "
            "when dscr) then commits FCP_HorizontalStart fcp_h_start, FCP_Offset fcp_offset, "
            "FCP_BitWidth fcp_bit_width, FCP_TailWidth fcp_tail_width (each 0..3), "
            "FCP_GuardEnable fcp_guard_enable and FCP_GuardPolarity fcp_guard_polarity alone. "
            "From the commit point the DRQ is followed in its row by the guard UI, driven to "
            "its polarity, and fcp_tail_width tail UIs holding the bus level. Raises "
            "ValueError for an intervals_per_phase below 86 (too few to place the commit), or "
            "a cell past Column 15 or in Columns 2..14 of Rows 2..4.");
    defDemo(m, demoDomains, "make_immediate_scrambler_levels", &MakeImmediateScramblerLevels,
            {num("samples_per_channel", 0, kMaxDemoSamplesPerChannel, py::int_(32)),
            opt("mid_interval", py::bool_(false))},
            "Test fixture: one scrambled PCM port; a single-ranked write clears ScramblerEn "
            "mid-stream (immediate). mid_interval=True lands the reconfigure mid-interval.");
    defDemo(m, demoDomains, "make_immediate_sample_size_levels", &MakeImmediateSampleSizeLevels,
            {num("samples_per_channel", 0, kMaxDemoSamplesPerChannel, py::int_(32)),
            num("from_size", 0, 31, py::int_(23)),
            num("to_size", 0, 31, py::int_(15)),
            num("rows_into_sample", 0, 63, py::int_(8))},
            "Test fixture: one scrambled PCM port; a single-ranked write changes SampleSize "
            "from from_size to to_size (register values, bits - 1) with the reconfigure "
            "rows_into_sample rows into a sample, so that sample is in flight across it.");
    defDemo(m, demoDomains, "make_immediate_skipping_denominator_levels", &MakeImmediateSkippingDenominatorLevels,
            {num("intervals_per_phase", 0, kMaxDemoSamplesPerChannel, py::int_(64)),
            num("numerator", 1, 255, py::int_(1)),
            num("from_denominator", 1, 255, py::int_(4)),
            num("to_denominator", 1, 255, py::int_(8))},
            "Test fixture: one unscrambled 16-bit PCM port carrying a ramp, skipping by "
            "numerator / from_denominator; after intervals_per_phase intervals a "
            "single-ranked write sets SLC_SkippingDenominator to to_denominator at an "
            "interval boundary, and the port skips by the new ratio for intervals_per_phase "
            "more.");
    defDemo(m, demoDomains, "make_enablech_curr_write_levels", &MakeEnableChCurrWriteLevels,
            {num("samples_per_channel", 0, kMaxDemoSamplesPerChannel, py::int_(32)),
            num("interval", 0, kMaxRegisterField12, py::int_(0))},
            "Test fixture: one PCM port committed with Interval=`interval`; a WriteA32 then "
            "re-asserts EnableCh0 directly at its _CURR address (0xC1). The decode must flag "
            "the command's enablech_curr_error iff interval != 0 (Interval > 1 Row). Its "
            "samples are the widest, up to 16 bits, one interval of one-bit rows carries, so "
            "every interval decodes audio. Raises ValueError for a samples_per_channel x "
            "(interval + 1) above 3072000 Rows (48000 samples at a 64-row Interval).");
    defDemo(m, demoDomains, "make_running_port_write_levels", &MakeRunningPortWriteLevels,
            {num("samples_per_channel", 0, kMaxDemoSamplesPerChannel),
            num("offset", 0, 255),
            num("value", 0, 255),
            num("base", 0, 0xFFFFFFFFLL, py::int_(0x2000)),
            opt("before_run", py::bool_(false))},
            "Test fixture: one running PCM port; a single WriteA32 writes `value` to the "
            "register at `base` + `offset` (at most 0xFFFFFFFF, else ValueError; the default "
            "base is dp0's block) mid-stream, or with `before_run` as the last setup write "
            "before the SSCR (the wire keeps the committed config).");
    m.attr("demo_arg_domains") = demoDomains;

    m.def("decode_codeword", [](py::handle rawArg) {
        const std::uint16_t raw = intArg<std::uint16_t>(rawArg, "decode_codeword", "raw");
        U8 value = 0; bool isControl = false, isComma = false;
        bool valid = C8b10bDecoder::DecodeSymbol(raw, value, isControl, isComma);
        py::dict d;
        d["valid"] = valid;
        d["value"] = value;
        d["is_control"] = isControl;
        d["is_comma"] = isComma;
        return d;
    }, py::arg("raw"),
       "Decode one raw 10-bit 8b/10b codeword (a@bit9..j@bit0): {valid, value, "
       "is_control, is_comma}. Exposes the symbol decoder for both running-disparity "
       "forms so tests can verify RD-/RD+ coverage.");

    m.def("encode_codeword", [](py::handle valueArg) {
        const std::uint8_t value = intArg<std::uint8_t>(valueArg, "encode_codeword", "value");
        return static_cast<int>(C8b10bDecoder::EncodeByte(value));
    }, py::arg("value"),
       "Test hook: the raw 10-bit D-code symbol (a@bit9..j@bit0) EncodeByte emits for `value`.");

    m.def("register_reset", [](py::handle addrArg) {
        const std::uint32_t addr = intArg<std::uint32_t>(addrArg, "register_reset", "address");
        return (int)CRegisterModel::resetOf(addr);
    }, py::arg("address"),
       "Spec-defined reset byte the decode model uses for the register at `address` "
       "(what an un-written register reads as). Cross-checked vs data/registers.json.");

    m.def("register_read_only", [](py::handle addrArg) {
        const std::uint32_t addr = intArg<std::uint32_t>(addrArg, "register_read_only", "address");
        return CRegisterModel::IsReadOnly(addr);
    }, py::arg("address"),
       "Test hook: True when a WriteA32 to `address` changes nothing because the byte is "
       "read-only (a register whose fields are all RO, or a CDS _CURR alias).");

    m.def("register_rw1c_mask", [](py::handle addrArg) {
        const std::uint32_t addr = intArg<std::uint32_t>(addrArg, "register_rw1c_mask", "address");
        return static_cast<int>(CRegisterModel::Rw1cMask(addr));
    }, py::arg("address"),
       "Test hook: the write-1-to-clear bits of the register at `address` (0 when none).");

    m.def("register_write_is_immediate", [](py::handle addrArg) {
        const std::uint32_t addr = intArg<std::uint32_t>(addrArg, "register_write_is_immediate", "address");
        return CRegisterModel().WriteIsImmediate(addr);
    }, py::arg("address"),
       "Test hook: True when a WriteA32 to `address` takes committed effect at once "
       "(a single-ranked register or a writable _CURR alias), False when it stages in "
       "_NEXT or the byte is read-only (see register_read_only).");

    m.def("_token_symbol", [](py::handle tokenArg) {
        const int token = intArg<int>(tokenArg, "_token_symbol", "token");
        return static_cast<int>(C8b10bDecoder::EncodeToken(token));
    }, py::arg("token"),
       "Test hook: the raw 10-bit symbol of Robust Token `token` (0..15); 0 otherwise.");

    m.def("_parse_cds_test", [](const std::vector<bool>& bits, py::handle hubDepthsArg,
                                bool shortSpacer) {
        const std::vector<int> hubDepths = listArg<int>(hubDepthsArg, "_parse_cds_test",
                                                        "hub_depths");
        CCommandTransportParser parser;
        int depths[swi3s::kMaxPeripherals] = {0};
        for (int i = 0; i < swi3s::kMaxPeripherals && i < (int)hubDepths.size(); ++i)
            depths[i] = hubDepths[i];
        parser.SetHubDepths(depths);
        parser.SetShortProtocolSpacer(shortSpacer);
        py::list out;
        for (size_t k = 0; k < bits.size(); ++k) {
            if (!parser.PushCdsBit(bits[k], (U64)k)) continue;
            const SwI3sCommand& c = parser.Command();
            py::dict d;
            d["phase"] = c.PhaseName();
            d["command"] = c.CommandName();
            d["header_valid"] = c.headerValid;
            d["crc_valid"] = c.crcValid;
            d["device_mask"] = (int)c.deviceMask;
            d["packet_length"] = (int)c.packetLength;
            d["peripheral_response"] = c.peripheralResponse;
            d["manager_response"] = c.managerResponse;
            out.append(d);
        }
        return out;
    }, py::arg("bits"), py::arg("hub_depths") = py::list(),
       py::arg("short_spacer") = false,
       "Test hook: push CDS bits through a command parser with the given hub depths and "
       "ShortProtocolSpacer; returns one dict per completed phase (phase, command, "
       "header_valid, crc_valid, device_mask, packet_length, peripheral_response, "
       "manager_response).");

    m.def("_cds_symbols_test", [](const std::vector<bool>& bits) {
        C8b10bDecoder dec;
        py::list out;
        for (size_t k = 0; k < bits.size(); ++k) {
            C8b10bDecoder::Symbol sym;
            if (!dec.PushBit(bits[k], sym) || k + 1 < swi3s::kSymbolBits) continue;
            int kind = 0, value = -1;
            classifySymbol(sym, kind, value);
            py::dict d;
            d["kind"] = kind;
            d["value"] = value;
            d["raw"] = static_cast<int>(sym.raw);
            out.append(d);
        }
        return out;
    }, py::arg("bits"),
       "Test hook: the symbols decode_symbols reports for CDS bits `bits` (kind, value, raw "
       "per symbol, classified as decode_symbols classifies them).");

    // Test hook for the hub-delay decode path: build a Ping CDS bitstream whose
    // device tokens are 0,1,..,11, inserting 2*(emit_depth[i]-emit_depth[i-1])
    // gap bits before device i's token (a peripheral N hubs deep responds 2*N
    // frame rows late). Decode it through a parser configured with parse_depths
    // and return the 12 decoded ping tokens. With parse_depths == emit_depths the
    // tokens come back 0..11; with mismatched depths they garble.
    m.def("_hub_ping_test", [](py::handle emitArg, py::handle parseArg) {
        const std::vector<int> emitDepths = listArg<int>(emitArg, "_hub_ping_test", "emit_depths");
        const std::vector<int> parseDepths = listArg<int>(parseArg, "_hub_ping_test",
                                                          "parse_depths");
        auto depthAt = [](const std::vector<int>& v, int i) {
            return (i >= 0 && i < (int)v.size()) ? v[i] : 0;
        };
        std::vector<bool> bits;
        auto appendSym = [&](U16 s) { for (int i = 9; i >= 0; --i) bits.push_back((s >> i) & 1); };
        appendSym(C8b10bDecoder::CommaSymbol());
        int hdr[6] = { swi3s::kPhaseGetStatus, 0xF, 0xF, 0xF, 0, 1 };
        for (int t : hdr) appendSym(C8b10bDecoder::EncodeToken(t));
        U8 pkt[1] = { 0x00 };
        appendSym(C8b10bDecoder::EncodeByte(pkt[0]));
        U16 crc = CCrc16::Compute(pkt, 1);
        appendSym(C8b10bDecoder::EncodeByte(crc >> 8));
        appendSym(C8b10bDecoder::EncodeByte(crc & 0xFF));
        appendSym(0x155);   // MP spacer
        for (int i = 0; i < swi3s::kMaxPeripherals; ++i) {
            int gap = 2 * (depthAt(emitDepths, i) - (i > 0 ? depthAt(emitDepths, i - 1) : 0));
            for (int g = 0; g < gap; ++g) bits.push_back(false);   // hub-delay gap bits
            appendSym(C8b10bDecoder::EncodeToken(i));              // distinct token per device
        }
        appendSym(0x155);

        CCommandTransportParser parser;
        int depths[swi3s::kMaxPeripherals] = {0};
        for (int i = 0; i < swi3s::kMaxPeripherals; ++i) depths[i] = depthAt(parseDepths, i);
        parser.SetHubDepths(depths);
        py::list out;
        for (size_t k = 0; k < bits.size(); ++k) {
            if (parser.PushCdsBit(bits[k], (U64)k)) {
                const SwI3sCommand& c = parser.Command();
                for (int i = 0; i < swi3s::kMaxPeripherals; ++i) out.append(c.pingStatus[i]);
                return out;
            }
        }
        for (int i = 0; i < swi3s::kMaxPeripherals; ++i) out.append(-2);   // no command decoded
        return out;
    }, py::arg("emit_depths"), py::arg("parse_depths"),
       "Test hook: decode a synthetic hub-delayed Ping; returns 12 ping tokens.");

    // The value-change reader of a VCD (VcdReader.h). swi3s_studio/ingest/vcd.py feeds it
    // the file's bytes and words every warning and error from what it returns.
    py::class_<VcdScanner>(m, "VcdScanner")
        .def_static("capture", [](py::bytes clock, py::bytes data, py::handle budgetArg,
                                  py::handle everyArg, py::handle perEdgeArg) {
                const char* fn = "VcdScanner.capture";
                const auto budget = intArg<std::int64_t>(budgetArg, fn, "budget");
                const auto checkEvery = intArg<std::int64_t>(everyArg, fn, "check_every");
                const auto bytesPerEdge = intArg<std::int64_t>(perEdgeArg, fn, "bytes_per_edge");
                return std::unique_ptr<VcdScanner>(new VcdScanner(
                    std::string(clock), std::string(data), budget, checkEvery, bytesPerEdge,
                    &PyMem_RawRealloc, &PyMem_RawFree));
            }, py::arg("clock"), py::arg("data"), py::arg("budget"), py::arg("check_every"),
            py::arg("bytes_per_edge"),
            "A scanner that collects the edges of the idents `clock` and `data` (UTF-8 bytes), "
            "checking every `check_every` edges that edges * `bytes_per_edge` is within "
            "`budget` (0: no check).")
        .def_static("counts", [](py::handle maxArg) {
                const auto maxChanges = intArg<std::int64_t>(maxArg, "VcdScanner.counts",
                                                             "max_changes");
                return std::unique_ptr<VcdScanner>(new VcdScanner(maxChanges));
            }, py::arg("max_changes"),
            "A scanner that counts the transitions of every ident, stopping at the change after "
            "`max_changes` changes (< 0: no limit).")
        .def("feed", [](VcdScanner& s, py::bytes chunk) {
                char* p = nullptr;
                Py_ssize_t n = 0;
                if (PyBytes_AsStringAndSize(chunk.ptr(), &p, &n) != 0) throw py::error_already_set();
                Exclusive claim(s.guard, "VcdScanner.feed", allowed("VcdScanner.feed"),
                                State::Running, State::Idle, scannerHint);
                py::gil_scoped_release rel;
                testpause::point("feed");
                const int status = s.feed(reinterpret_cast<const std::uint8_t*>(p),
                                          static_cast<std::size_t>(n));
                if (status != VcdScanner::kOk) claim.setAfter(State::Done);
                return status;
            }, py::arg("chunk"),
            "Read the next bytes of the file: 0 to go on, 1 once the change limit is reached, 2 "
            "on an error (see error()). Feed from one thread; a scanner that returned 1 or 2 "
            "has stopped and refuses more.")
        .def("finish", [](VcdScanner& s) {
                Exclusive claim(s.guard, "VcdScanner.finish", allowed("VcdScanner.finish"),
                                State::Running, State::Done, scannerHint);
                return s.finish();
            }, "The end of the file; returns as feed() does. The scanner has stopped after it.")
        .def("error", [](VcdScanner& s) -> py::object {
                const Shared claim(s.guard, "VcdScanner.error", allowed("VcdScanner.error"),
                                   scannerHint);
                switch (s.error()) {
                case VcdScanner::kBadStamp:
                    return py::make_tuple("stamp", py::bytes(s.errorToken()));
                case VcdScanner::kTooLong:
                    return py::make_tuple("too_long");
                case VcdScanner::kTooLarge:
                    return py::make_tuple("too_large", s.errorEdges(), s.errorTime());
                case VcdScanner::kNoMemory:
                    return py::make_tuple("memory");
                default:
                    return py::none();
                }
            },
            "None, ('stamp', token), ('too_long',), ('too_large', edges, time) or ('memory',).")
        .def("capture_result", [](VcdScanner& s) {
                requireMode(s, true, "VcdScanner.capture_result");
                Exclusive claim(s.guard, "VcdScanner.capture_result",
                                allowed("VcdScanner.capture_result"), State::Running,
                                State::Consumed, scannerHint);
                py::dict d;
                d["clock_edges"] = releaseEdges(s.line(0).edges);
                d["data_edges"] = releaseEdges(s.line(1).edges);
                d["initial"] = py::make_tuple(s.line(0).init, s.line(1).init);
                d["missing"] = py::make_tuple(s.line(0).last < 0, s.line(1).last < 0);
                d["ascending"] = py::make_tuple(s.line(0).ascending, s.line(1).ascending);
                d["xz"] = vcdNotes(s, &VcdScanner::Line::xz);
                d["unread"] = vcdNotes(s, &VcdScanner::Line::unread);
                d["same"] = vcdNotes(s, &VcdScanner::Line::same);
                d["back"] = py::make_tuple(s.backCount(), s.backFirst());
                d["bare"] = s.bare();
                d["open_block"] = s.hasOpenBlock() ? py::object(py::bytes(s.openBlock()))
                                                   : py::object(py::none());
                d["header_open"] = s.headerOpen();
                return d;
            },
            "The edges (uint64 arrays, handed over once), initial levels, lines with no 0/1 "
            "value, whether each line's edges are ascending, and the notes of a capture scan. "
            "Read once the scanner has stopped; a second call raises.")
        .def("counts_result", [](VcdScanner& s) {
                requireMode(s, false, "VcdScanner.counts_result");
                const Shared claim(s.guard, "VcdScanner.counts_result",
                                   allowed("VcdScanner.counts_result"), scannerHint);
                py::list pairs;
                for (const auto& pr : s.counts())
                    pairs.append(py::make_tuple(py::bytes(pr.first), pr.second));
                return py::make_tuple(pairs, s.cut(), s.lastTimeRead());
            },
            "([(ident, transitions)] in the order of first transition, cut, last time read), "
            "once the scanner has stopped.");

    m.def("decode_saleae_v3_deltas", [](py::handle bufArg, py::handle offArg,
                                        py::handle nbytesArg) {
        const auto off = intArg<std::size_t>(offArg, "decode_saleae_v3_deltas", "off");
        const auto nbytes = intArg<std::size_t>(nbytesArg, "decode_saleae_v3_deltas", "nbytes");
        // Decode `nbytes` of the Saleae version-3 base-128 transition-delta codec at
        // byte offset `off` in `buf` into an int64 array of deltas (each >= 1). A byte
        // < 0x40 is a single-byte code; otherwise the first byte is the MSB digit
        // (byte - 0x40), interior bytes >= 0x80 are digits (byte - 0x80), and the first
        // byte < 0x80 terminates (raw low digit). Equal to the Python decode_v3_deltas
        // for every code whose delta fits int64; any other code throws. This is the hot loop when
        // reading 100s-of-millions-of-edges .sal captures, so it lives in C++.
        const py::array_t<std::uint8_t> buf = byteBuffer(bufArg);
        const std::size_t total = static_cast<std::size_t>(buf.size());
        if (off > total || nbytes > total - off)
            throw std::invalid_argument("decode_saleae_v3_deltas: range past end of buffer");
        // The two passes read the range as the buffer rule above allows, with the GIL released.
        const Held<std::uint8_t> bytes = held<std::uint8_t>(bufArg, buf, off, nbytes);
        const std::uint8_t* const begin = bytes.data;
        const std::uint8_t* const end = begin + nbytes;
        // Pass 1: count codes, so the output is allocated exactly once.
        std::size_t count = 0;
        {
            py::gil_scoped_release rel;
            const std::uint8_t* p = begin;
            while (p < end) {
                if (*p++ < 0x40) { ++count; continue; }   // single-byte code
                while (p < end && *p >= 0x80) ++p;        // interior digits
                if (p < end) ++p;                         // terminal digit
                ++count;
            }
        }
        py::array_t<std::int64_t> out(static_cast<py::ssize_t>(count));
        std::int64_t* o = out.mutable_data();
        // Pass 2: accumulate each code's base-128 value; the bytes are pass 1's, so it writes
        // `count` of them.
        bool overflow = false;
        {
            py::gil_scoped_release rel;
            testpause::point("v3_deltas.pass2");
            const std::uint8_t* p = begin;
            std::size_t k = 0;
            // val * 128 + digit + 1 must fit int64: a digit that would take the delta past
            // INT64_MAX refuses the code.
            constexpr std::int64_t kMax = std::numeric_limits<std::int64_t>::max();
            while (p < end && !overflow) {
                std::uint8_t b = *p++;
                if (b < 0x40) { o[k++] = static_cast<std::int64_t>(b) + 1; continue; }
                std::int64_t val = static_cast<std::int64_t>(b) - 0x40;   // MSB digit
                while (p < end) {
                    std::uint8_t bb = *p++;
                    const bool interior = bb >= 0x80;
                    const std::int64_t digit = interior ? bb - 0x80 : bb;
                    if (val > (kMax - digit - 1) / 128) { overflow = true; break; }
                    val = val * 128 + digit;
                    if (!interior) break;                                 // terminal digit
                }
                if (overflow) break;
                o[k++] = val + 1;
            }
        }
        if (overflow)
            throw std::invalid_argument(
                "decode_saleae_v3_deltas: a delta code is too long for int64");
        return out;
    }, py::arg("buf"), py::arg("off"), py::arg("nbytes"),
       "Decode a Saleae v3 base-128 transition-delta run (uint8 buffer, offset, length) "
       "to an int64 delta array (each >= 1). buf is a buffer of single-byte integer items "
       "(bytes, bytearray, memoryview, mmap, a uint8 or int8 array), read as its bytes, or an "
       "integer array or list, read as its elements, each 0..255; a buffer that is no NumPy "
       "array is C-contiguous. A bytes-owned buffer is read in place and any other is copied "
       "over the range read. Raises TypeError for any other buf, a non-integer element (a "
       "bool one in every kind of buf) or a buffer that is not contiguous, ValueError naming "
       "the first element outside 0..255, a range past its end or a code whose delta does "
       "not fit int64.");
}

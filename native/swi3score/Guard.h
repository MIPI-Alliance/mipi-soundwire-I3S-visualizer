// The state guard of every object the bindings hand to Python (Decoder, the sample sources,
// VcdScanner).
//
// RULE: a call made in the wrong state raises RuntimeError naming the call and the state; no
// call waits for another; a result handed to Python stays valid, and unchanged, until Python
// drops it; nothing a Python caller does from any thread crashes the process.
//
// Each object holds one atomic State and a count of shared readers. A call takes a claim at the
// binding: Exclusive moves the state from an allowed set into a "during" state with one
// compare-and-swap and stores its "after" state when it ends; Shared counts itself as a reader
// while the state is in an allowed set. Both are try-only: a claim that cannot be taken throws,
// so a claim may be held while the GIL is taken back without risk of deadlock. Which states each
// call allows is the table in bindings.cpp (swi3score._call_states()).
#pragma once

#include <atomic>
#include <chrono>
#include <cstring>
#include <stdexcept>
#include <string>
#include <string_view>
#include <thread>

namespace swi3score {

// A sample source is Decoded once a Decoder's run over it finished, and Consumed when only a
// window read has read it; a VcdScanner is Consumed once its edges were handed over.
enum class State : unsigned { Idle, Running, Done, Released, Consumed, Decoded };
using States = unsigned;   // a set of State, one bit each
constexpr States bit(State s) { return 1u << static_cast<unsigned>(s); }
constexpr States kAnyState = 0x3Fu;

inline const char* stateName(State s)
{
    switch (s) {
    case State::Idle: return "idle";
    case State::Running: return "running";
    case State::Done: return "done";
    case State::Released: return "released";
    case State::Consumed: return "consumed";
    case State::Decoded: return "decoded";
    }
    return "?";
}

struct Guarded {
    std::atomic<State> state{State::Idle};
    std::atomic<int> readers{0};
};

// What a refused call tells its caller about the state it found.
using Hint = const char* (*)(State);

[[noreturn]] inline void refuse(const char* call, State s, Hint hint)
{
    std::string msg = std::string("swi3score: ") + call + " is not allowed in state '" +
                      stateName(s) + "'";
    const char* why = hint ? hint(s) : nullptr;
    if (why && *why) msg += std::string(": ") + why;
    throw std::runtime_error(msg);
}

// A claim taken with `deferred` returns the object to the state it found unless commit() is
// called, so a call that needs two claims changes nothing when the second is refused. A claim
// taken from a state in `keep` returns the object to that state rather than to `after`.
class Exclusive {
public:
    Exclusive(Guarded& g, const char* call, States from, State during, State after, Hint hint,
              bool deferred = false, States keep = 0)
        : mG(g), mAfter(after), mCommitted(!deferred)
    {
        State cur = g.state.load();
        do {
            if (!(from & bit(cur))) refuse(call, cur, hint);
        } while (!g.state.compare_exchange_weak(cur, during));
        mPrev = cur;
        if (keep & bit(cur)) mAfter = cur;
        if (g.readers.load() != 0) {
            g.state.store(cur);
            refuse(call, cur, [](State) { return "another call is reading this object"; });
        }
    }
    ~Exclusive() { mG.state.store(mCommitted ? mAfter : mPrev); }
    void setAfter(State s) { mAfter = s; }
    void commit() { mCommitted = true; }
    Exclusive(const Exclusive&) = delete;
    Exclusive& operator=(const Exclusive&) = delete;

private:
    Guarded& mG;
    State mAfter;
    State mPrev = State::Idle;
    bool mCommitted;
};

class Shared {
public:
    Shared(Guarded& g, const char* call, States allowed, Hint hint) : mG(g)
    {
        g.readers.fetch_add(1);
        const State cur = g.state.load();
        if (!(allowed & bit(cur))) {
            g.readers.fetch_sub(1);
            refuse(call, cur, hint);
        }
    }
    ~Shared() { mG.readers.fetch_sub(1); }
    Shared(const Shared&) = delete;
    Shared& operator=(const Shared&) = delete;

private:
    Guarded& mG;
};

// Test-only pause points, one at the entry of each section that runs with the GIL released.
// swi3score._pause_test(name) arms one; the next call to reach it parks there until
// _resume_test(). Disarmed, a point is one relaxed atomic load.
namespace testpause {
inline constexpr const char* kPoints[] = {"run", "audio_columns.fill", "bit_samples.fill",
                                          "window.replay", "feed", "v3_deltas.pass2"};
inline constexpr int kPointCount = sizeof(kPoints) / sizeof(kPoints[0]);
inline std::atomic<int> armed{-1};
inline std::atomic<bool> parked{false};
inline std::atomic<bool> released{false};

inline int index(std::string_view name)
{
    for (int i = 0; i < kPointCount; ++i)
        if (name == kPoints[i]) return i;
    return -1;
}

inline void point(const char* name)
{
    if (armed.load(std::memory_order_relaxed) < 0) return;
    int want = index(name);
    if (!armed.compare_exchange_strong(want, -1)) return;
    parked.store(true);
    while (!released.load()) std::this_thread::sleep_for(std::chrono::milliseconds(1));
    released.store(false);
    parked.store(false);
}
}  // namespace testpause

}  // namespace swi3score

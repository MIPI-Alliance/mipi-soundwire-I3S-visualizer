"""LinkSet: ordering, the active Link across add/remove, default names, rename, replace."""
import pytest

from swi3s_studio.links import LinkSet


def test_empty_set_has_no_active_link():
    s = LinkSet()
    assert len(s) == 0 and s.active is None and s.active_index == -1


def test_first_add_becomes_active_later_adds_do_not():
    s = LinkSet()
    a, b = object(), object()
    s.add(a)
    s.add(b)
    assert s.active.session is a        # adding a Link never changes what the panels show
    assert [e.name for e in s] == ["Link 1", "Link 2"]


def test_default_name_reuses_the_smallest_free_number():
    s = LinkSet()
    for _ in range(3):
        s.add(object())
    s.remove(1)                         # "Link 2" gone
    assert s.add(object()).name == "Link 2"
    assert s.add(object()).name == "Link 4"


def test_a_renamed_link_frees_its_default_number():
    s = LinkSet()
    s.add(object())
    s.rename(0, "  Speaker bus ")
    assert s[0].name == "Speaker bus"   # trimmed
    assert s.add(object()).name == "Link 1"


@pytest.mark.parametrize("odd", ["Link \u00b2", "Link \u0663", "Link \uff11", "Link 1\u00b2",
                                 "Link " + "9" * 5000, "Link 1_0"],
                         ids=["superscript", "arabic-indic", "fullwidth", "digit-superscript",
                              "5000-digits", "underscore"])
def test_a_name_that_only_looks_like_a_default_number_does_not_break_naming(odd):
    """Only ASCII digits make a default number, so any user-chosen name is safe to keep."""
    s = LinkSet()
    s.add(object())
    s.rename(0, odd)
    assert s.add(object()).name == "Link 1"
    s.rename(1, "Link 3")
    assert s.add(object()).name == "Link 1"
    assert s.add(object()).name == "Link 2"


def test_rename_rejects_an_empty_name():
    s = LinkSet()
    s.add(object())
    with pytest.raises(ValueError):
        s.rename(0, "   ")
    assert s[0].name == "Link 1"


@pytest.mark.parametrize("active, removed, expect", [
    (2, 0, 1),     # removing an earlier Link: the same Link stays active, one place down
    (0, 2, 0),     # removing a later Link: unaffected
    (1, 1, 1),     # removing the active Link: its successor becomes active
    (2, 2, 1),     # removing the active LAST Link: the new last becomes active
])
def test_remove_keeps_a_sensible_active_link(active, removed, expect):
    s = LinkSet()
    sessions = [object() for _ in range(3)]
    for x in sessions:
        s.add(x)
    s.set_active(active)
    survivor = s.active.session if active != removed else None
    s.remove(removed)
    assert s.active_index == expect
    if survivor is not None:
        assert s.active.session is survivor


def test_removing_the_only_link_empties_the_set():
    s = LinkSet()
    s.add(object())
    s.remove(0)
    assert s.active is None and s.active_index == -1


def test_replace_leaves_one_active_link_with_the_first_default_name():
    s = LinkSet()
    s.add(object())
    s.add(object())
    s.rename(0, "old")
    new = object()
    entry = s.replace(new, view="state")
    assert len(s) == 1 and s.active is entry
    assert entry.session is new and entry.name == "Link 1" and entry.view == "state"


def test_set_active_out_of_range_raises():
    s = LinkSet()
    s.add(object())
    with pytest.raises(IndexError):
        s.set_active(1)


def test_index_of_is_by_identity():
    s = LinkSet()
    a, b = [], []                       # equal values, distinct objects
    s.add(a)
    s.add(b)
    assert s.index_of(b) == 1 and s.index_of(object()) == -1


class _Rate:
    def __init__(self, hz):
        self.sample_rate_hz = hz


@pytest.mark.parametrize("hz", [1, 6_250_000, 500_000_000, 781_250_000.0, 1e9, 3.3333e8])
def test_sample_round_trips_through_global_time(hz):
    """The single-Link invariant rests on this: with offset 0, sample -> ps -> sample is
    the identity, so nothing a single Link shows can move."""
    s = LinkSet()
    link = s.add(_Rate(hz))
    for n in (0, 1, 2, 3, 999_999, 2**31 + 7, 123_456_789_012):
        assert link.to_sample(link.to_ps(n)) == n


def test_offset_shifts_global_time_and_may_be_negative():
    s = LinkSet()
    link = s.add(_Rate(1_000_000))            # 1 µs per sample
    link.offset_ps = -2_500_000               # -2.5 µs
    assert link.to_ps(0) == -2_500_000
    assert link.to_ps(10) == 7_500_000
    assert link.to_sample(0) == 2              # 2.5 samples: round half to even
    assert link.to_sample(link.to_ps(10)) == 10


def test_two_links_at_different_rates_meet_at_the_same_instant():
    s = LinkSet()
    a = s.add(_Rate(500_000_000))              # 2 ns per sample
    b = s.add(_Rate(125_000_000))              # 8 ns per sample
    b.offset_ps = 1_000                        # b started 1 ns later
    t = a.to_ps(4001)                          # 8.002 µs
    assert b.to_sample(t) == 1000             # (8002 ns - 1 ns) / 8 ns = 1000.125
    assert a.to_ps(4001) - b.to_ps(1000) == 1_000


# ---- every by-index method against a list model ----

_INDICES = [-4, -3, -1, 0, 2, 3, True, False, 1.0, 1.5, "1", None]


def _np_index():
    import numpy as np
    return np.int64(1)


class _Rated:
    sample_rate_hz = 1_000_000


def _three(active: int) -> LinkSet:
    s = LinkSet()
    for i in range(3):
        s.add(_Rated(), name=f"L{i}")
    s.set_active(active)
    return s


def _state(s: LinkSet):
    return [(e.session, e.name) for e in s], s.active_index


def _model(method, index, active):
    """What `method` does to a 3-Link list with `active` at `index` when the index is checked:
    the expected (entries as names, active index, return), or the exception type."""
    names = ["L0", "L1", "L2"]
    if isinstance(index, (bool, float, str)) or index is None:
        return TypeError
    i = int(index)
    if not 0 <= i < 3:
        return IndexError
    if method == "getitem":
        return names, active, names[i]
    if method == "set_active":
        return names, i, None
    if method == "remove":
        kept = names[:i] + names[i + 1:]
        new_active = (names.index("L%d" % active) - (i < active) if i != active
                      else min(i, len(kept) - 1))
        return kept, new_active, None
    if method == "rename":
        names[i] = "renamed"
        return names, active, None
    return names, active, "converted"           # convert, either end


def _call(s: LinkSet, method, index):
    if method == "getitem":
        return s[index].name
    if method == "set_active":
        return s.set_active(index)
    if method == "remove":
        return s.remove(index)
    if method == "rename":
        return s.rename(index, "renamed")
    if method == "convert-src":
        s.convert(5, index, 0)
        return "converted"
    s.convert(5, 0, index)
    return "converted"


@pytest.mark.parametrize("active", [0, 2])
@pytest.mark.parametrize("index", _INDICES + ["np1"], ids=repr)
@pytest.mark.parametrize("method", ["getitem", "set_active", "remove", "rename",
                                    "convert-src", "convert-dst"])
def test_every_by_index_method_checks_the_index(method, index, active):
    """Every LinkSet method that takes a Link index equals the same operation on a list with a
    checked index, or raises (IndexError for an index outside 0..len-1, a negative one
    included; TypeError for a bool, float, text or None) naming the Link and leaves the set
    unchanged. A numpy integer is an index."""
    if index == "np1":
        index = _np_index()
    s = _three(active)
    before = _state(s)
    want = _model(method, index, active)
    if isinstance(want, type):
        with pytest.raises(want, match="Link"):
            _call(s, method, index)
        assert _state(s) == before
        return
    names, new_active, ret = want
    got = _call(s, method, index)
    assert [e.name for e in s] == names
    assert s.active_index == new_active
    assert got == ret

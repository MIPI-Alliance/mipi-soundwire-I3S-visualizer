"""A reading the reference outcomes mark right reads right here.

tests/fixtures/transport_reference_outcomes.json holds, for every case of the transport family
(tests/transport_cases.py), whether a reference build of the store read the case's gaps and its
rate right by the oracle (`transport_cases.verdict`), and tests/fixtures/transport_reference_gaps.json
the gaps that build read on every flow-controlled case. Both were generated once by reading the
same cases with that build. Each case marked right on both counts must read right on both
here, every flow-controlled case must read that build's gaps, and the fixtures name every case
of the family, so a case added without an outcome fails.
"""
from __future__ import annotations

import json
import os

import pytest
import transport_cases

from swi3s_studio.store.audio_store import AudioStore

_FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures",
                        "transport_reference_outcomes.json")
with open(_FIXTURE, encoding="utf-8") as _f:
    REFERENCE = json.load(_f)
with open(os.path.join(os.path.dirname(_FIXTURE), "transport_reference_gaps.json"),
          encoding="utf-8") as _f:
    REFERENCE_GAPS = json.load(_f)
CASES = {cid: (make, flow) for cid, make, flow in transport_cases.cases()}


def test_the_fixtures_name_every_case():
    assert sorted(REFERENCE) == sorted(CASES)
    assert sorted(REFERENCE_GAPS) == sorted(cid for cid, (_, flow) in CASES.items() if flow)


@pytest.mark.parametrize("cid", [c for c, ok in REFERENCE.items() if all(ok)])
def test_a_case_the_reference_reads_right_reads_right(cid):
    make, flow = CASES[cid]
    assert transport_cases.verdict(AudioStore, make(), flow) == (True, True)


@pytest.mark.parametrize("cid", sorted(REFERENCE_GAPS))
def test_a_flow_controlled_case_reads_the_reference_gaps(cid):
    make, flow = CASES[cid]
    st = AudioStore.from_audio_columns(transport_cases.transport_columns(make(), flow), {},
                                       capture_rate_hz=transport_cases.CAPTURE_HZ)
    assert st.transport_gaps(0, 1, 0).tolist() == REFERENCE_GAPS[cid]

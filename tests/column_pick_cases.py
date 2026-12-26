"""The DLV column pick's rule, as rows: (id, per-candidate scores, the polarity known or stored,
the pick). A score is (columns, inverted, CRC-valid commands, first CRC-valid command's sample).

The rule is native's column-scoring rule (`CColumnDetector.h`) restricted to single counts: the
candidate with the most CRC-valid commands, with at least two; ties go to the earlier first
CRC-valid command, then the smaller count. With no candidate at two or more the pick is
Safe-Lock-4 at the known or stored polarity, with no evidence. A pick is (columns, inverted,
evidence).
"""

CASES = [
    # The cut inside Safe-Lock-4 of a capture that commits 16 columns later: 4 holds more.
    ("safe-lock-4-over-16", [(4, False, 14, 9000), (4, True, 8, 9500), (16, False, 8, 400000),
                             (16, True, 0, None)], False, (4, False, True)),
    ("most-valid-wins", [(2, False, 3, 100), (8, False, 9, 5000)], False, (8, False, True)),
    ("tie-earlier-first", [(2, False, 5, 1000), (4, False, 5, 900)], False, (4, False, True)),
    ("tie-smaller-count", [(8, False, 5, 900), (4, False, 5, 900)], False, (4, False, True)),
    ("inverted-polarity", [(4, False, 0, None), (4, True, 6, 300)], False, (4, True, True)),
    ("one-command-is-no-evidence", [(4, False, 1, 100), (16, False, 0, None)], False,
     (4, False, False)),
    ("noise", [(2, False, 0, None), (4, False, 0, None), (8, True, 0, None)], False,
     (4, False, False)),
    ("noise-known-polarity", [(4, True, 0, None)], True, (4, True, False)),
    ("nothing-decoded", [], False, (4, False, False)),
]

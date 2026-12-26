# SWI3S Studio — User Guide

A pane-by-pane reference. For setup and build see `README.md` in the source tree;
for design, `docs/architecture.md` there. Neither ships with an installed or packaged
application.

## Modes

The **Mode** menu, first in the menu bar, selects one of three modes: *Bus Visualizer*
(⌘1), *Timing Calculator* (⌘2) and *Bus Analyzer* (⌘3). They share one window, one
bus-grid renderer, and one workspace file. (Keys are written as on macOS: on Windows and
Linux, ⌘ is Ctrl and ⌥ is Alt.)

- **Visualization** — plan a bus. Author an Interface + up to 12 data ports in a
  table; the Rows×Columns grid re-places live and a notifications list flags clashes
  and spec violations. The **Control Data Stream** (Column 0) is configured **per
  source** — an independent guard (Enable and Polarity 0 / 1), tail width, **drive type**
  (Normal / Special) and **end-drive-early** (Full / Early) for the Manager and each
  device, all reached through one **CDS Settings** dialog — rendered as one full-height
  universal symbol when every source shares it and split into labelled **M/P** glyphs when
  they diverge. Where a source departs from the ordinary case the CDS cell annotates it on a
  second line (`SP` for a Special drive type, `EDE` for an early release; a trailing `x`
  means the sources disagree).
  **Click a data port's coloured chip**, above its column, to set its number and name
  (**Data Port Number & Name**). The chip reads the name you give it, `Mic L`, or `DP17` while the
  port has none (the number is in the chip's tooltip), and the column is as wide as the chip's label needs, narrowing again for a shorter
  name, up to 200 px; a longer name is shortened with "…" and is whole in the chip's
  tooltip. The grid's colour key labels the port with its name, else its number.
  The **⤢** at the grid's top right, **Maximize Frame** or **View ▸ Maximize Pane** (⌘⇧M)
  gives the grid the whole page, with the data ports' colour key (the Bus Analyzer's Bus Grid
  key, a swatch per drawn port); again to restore, which hides the key. **Save Output (SVG)**
  draws the key either way. Dragging
  the divider above the grid to the top does the same, and the grid stays maximized across a
  switch to another mode and back.
  The Bus Grid and Save Output (JSON) build at most 1024 rows. A larger **Rows To Draw**
  is drawn to that limit and a Rows To Draw warning appears in the notifications.
  Load/Save the config as CSV; export the placed bus model as JSON (**File ▸ Export Bus Model (JSON)…**, or **Save Output (JSON)**); push it into Analysis as
  the *expected* config (in the Bus Analyzer, **Decode ▸ Import Visualizer CSV**, choosing the
  current authoring, to compare it with the decode).
  In the config CSV the per-source CDS settings are five rows of 13 values (the Manager,
  then Device 0–11): `CDS_GuardEnable_REG_PerSource`, `CDS_GuardPolarity_REG_PerSource`,
  `CDS_TailWidth_REG_PerSource`, `CDS_DriveType_REG_PerSource` and
  `CDS_EndDriveEarly_REG_PerSource`. Their older spellings, `CDS_` and the field name followed
  directly by `PerSource` (the guard enable spelt `GuardEnabled`), are still read; a file
  giving a row under both names repeats it, and the later row is used.
  A guard's enable and its polarity are two independent settings, as their two register
  fields are. Each guard control of the authoring panel — a data port's **Guard Enable /
  Polarity** cell, the **Guard Enable** and **Guard Polarity** rows of a port's Flow Control
  dialog, and the per-source dialog behind **CDS Settings ▸ Guard ▸ Per source…** — is an
  **Enable** checkbox beside a **Polarity** choice of 0 or 1. The polarity stays shown and
  editable with Enable off and is kept across turning Enable off and on; OK writes both, Cancel
  neither. The panel's guard cell shows the port's polarity beside its checkbox, and the CDS
  Settings summary names a source whose guard is off at polarity 1. A guard cell is drawn only
  where the guard is enabled, with that source's polarity.
  `CDS_GuardEnable_REG_PerSource` and `CDS_GuardPolarity_REG_PerSource` are read and written
  independently: the enable comes from its per-source row, else the scalar
  `CDS_GuardEnabled_REG`; the polarity from its per-source row, else the scalar
  `CDS_GuardPolarity_REG`, whatever the enables. A source whose guard is off keeps its
  polarity, which its expected CDS register carries and a saved config writes back. A saved
  workspace that holds the guard as one value per source (0 off, 1 Guard 0, 2 Guard 1) reads as
  off with polarity 0, on with polarity 0 and on with polarity 1.
  **Load Init (CSV)** opens a config CSV named `init.csv`. It looks for the file named by the
  environment variable `SWI3S_INIT_CSV`, then for `init.csv` next to the application (the
  repository root in a source checkout), then for `init.csv` in the working directory, and
  opens the first of these that exists. If none exists, or the file cannot be read, it opens
  the built-in demo config, and the status bar says why.
- **Timing** — dial in the PHY. Pick a spec source **per side** (Manager and Peripheral
  independently): **SWI3S PHY1**, **SWI3S PHY2**, **SWI3S PHY2 EDE** (the proposed
  PHY2 revision with EndDriveEarly), or **SoundWire 1.3 (1.2 V)** — so a mixed SWI3S ↔
  SoundWire bus is expressible. The plain proposed PHY2 revision is not a selector choice:
  it seeds the editable **Example** column. A SoundWire
  side is seeded with its SWI3S equivalents (each value re-measured between the SWI3S anchors
  for the side it is on), and the
  cross-spec divergences that are not converted are surfaced as caveats rather than hidden.
  The **Specification** column is read-only; only the **Example** column is editable. Enter
  bus length, per-lane slew, supply/noise, and output/input/Z-handover timing, and choose
  the Manager's **data launch** (analog delay, or a 2× / 4× clock grid), whether a
  **Handover UI** is allocated (on a fresh page, Reset or a spec change it takes the pair's
  allocation: ticked for PHY2 and SoundWire, cleared for PHY1 and EDE, a mixed pair taking the
  larger; ticked, the handover hold and contention inequalities of both columns each carry a
  1·UI term; cleared, a handover closes on device timing alone), whether the **Manager forces keeper** (it loads the keeper
  with the level it drives, so the Manager-releasing keeper inequality does not apply and reads
  "does not apply" with "—" for its margin and F_max; Reset clears it), and where the
  peripherals sit on the bus (**Peripheral Placement**). The bus length stays an input; the
  placement decides each Peripheral's distance from the Manager, in both columns:

  | choice | Manager ↔ Peripheral, contention and keeper inequalities | Peripheral A to Peripheral B |
  |---|---|---|
  | *Worst Per Inequality* (default) | each at its own worst distance, anywhere on the Bus Length range | setup pays two flights, hold none; both pay the trace mismatch |
  | *All near the Manager* | every Peripheral at 0 cm: t<sub>PD</sub> and t<sub>PD,mis</sub> are 0 | no flight; t<sub>PD,mis,AB</sub> is 0 |
  | *All at the far end* | every Peripheral at the Bus Length's maximum | no flight; t<sub>PD,mis,AB</sub> is 0 |
  | *Driver near, sampler far* | as Worst Per Inequality | the sampler at the Bus Length's maximum; no flight; the trace mismatch |
  | *Driver far, sampler near* | as Worst Per Inequality | the driver at the Bus Length's maximum; two flights, a cost on setup and a credit on hold; the trace mismatch |

  The clock reaches each Peripheral on the CLK trace and Peripheral A's data reaches
  Peripheral B on the DATA trace, so the Peripheral A to Peripheral B setup and hold
  inequalities each carry t<sub>PD,mis,AB</sub>, the length mismatch over the two Peripherals'
  separation, as a cost: t<sub>PD,mis</sub> with them at opposite ends of the bus and 0 with
  both at one end. Its term diagram draws Peripheral B's data arriving that much later than
  the clock's flight puts it on setup, and earlier on hold.

  The clock reaches a Peripheral on the CLK trace and its data returns to the Manager on the
  DATA trace, so the Peripheral-to-Manager setup and hold inequalities each carry
  t<sub>PD,mis</sub>, the length mismatch over the Peripheral's distance, as a cost after the
  data's flight back: subtracted on setup, and on hold taken off the two flights' credit, as
  the Manager-to-Peripheral inequalities carry it. It reads 0 under *All near the Manager* and
  the length mismatch over the Bus Length under the other choices; under *Worst Per
  Inequality* setup reads it at the Bus Length's maximum, and hold reads it at the Bus Length's
  minimum (0 with the default range). Its term diagram draws the clock's and the data's propagation from the
  Peripheral's launch, the data's the longer on setup and the shorter on hold.

  Under *All near the Manager* and *All at the far end* the diagram's Corner line names the
  distance ("peripherals at 0 cm", "peripherals at 30 cm") in place of a Bus Length pick, and
  under a driver choice a Peripheral A to Peripheral B setup or hold inequality's line names
  both ("driver at 30 cm, sampler at 0 cm"). The
  keeper inequalities read no flight, so no placement moves them. P→M and P→P contention net
  their flights to zero, but the releaser's clock rides the CLK trace and the acquirer's drive
  reaches it on the DATA trace, so every contention inequality pays the length mismatch as
  its last term, a cost: t<sub>PD,mis</sub> on M→P and P→M (M→P banks 2·t<sub>PD</sub> less
  it), and on P→P t<sub>PD,mis,AB</sub>, 0 with both Peripherals at one end. A side
  on the **EDE** source releases its **EDE Delay** (Handover Timing, per side) after its ramp
  reaches 80 %, in place of its t_DZ. The EDE Delay is a min / max range on the Example column
  (3–7 ns by default), entered like t_DD and t_ZD: the contention inequalities take its maximum
  and the keeper inequalities its minimum. The left column has no EDE Delay, since it releases
  each side by its t_DZ: its cells read "does not apply". A contention inequality shows that release as its parts,
  from the edge that opens the driven UI: the releaser's t_DD, its ramp to 80 %, the EDE
  Delay, and the UI back to the closing edge.
  **Save Example Settings** writes JSON (`example.json`). **Load Example Settings** reads JSON, and also YAML
  where PyYAML is installed; it reads files up to 1 MiB and refuses YAML aliases.
  **Copy Summary**, in **File** and in the page's right-click menu, and **⌘C** (Ctrl+C) while
  the focus is in the page outside a text or number box, puts the copied summary on the
  clipboard as plain text: a row per inequality with its number and name, the margin and
  F_MAX of each column and the difference between them, then each inequality's equation
  with each column's substituted numbers.
  **Export Results…**, beside them on the title's row and in **File**, writes the inequalities and results of
  both columns to a CSV file (`timing_results.csv`), its save dialog opening in the folder
  the last timing file was written to or read from. The file starts with the inputs, one
  name and value per row (the spec pickers, the ramp models, the SoundWire system size where
  a side is SoundWire, the data launch, *Manager forces keeper*, *Handover UI*, *Peripheral
  Placement*, the Clock Frequency Target, the advisory line where it has text and the
  application version), then a blank row and a table with a row per inequality per column:
  its number, its heading, the column, the equation, the substituted numbers, the margin in
  ns, F_MAX in MHz as the page shows it (FAIL, or empty where the page shows none) and the
  worst corner. Every inequality has a row in both columns; a column the inequality does not
  apply to reads *does not apply:* and the reason, its results empty. The text is plain
  ASCII: a subscript follows an underscore (Man_t_DD), − and · read - and *, ≥ reads >=,
  and a Greek letter is spelt out (tau). A file that cannot be written is named in a
  message. For a clocked launch the data launch selector's tooltip gives the rate
  up to which the Example column's Manager-to-Peripheral setup and hold legs pass, and marks
  a rate above it with a warning. Where the two columns launch differently, the tooltip names the
  column the selector drives and the column that keeps its analog delays by their headings. A saved value that is not a number (text, a flag, null, NaN) is ignored: Load Example keeps the box's value, while Open Timing Settings and a workspace restore set the box to the selected pair's default; a number outside its box's range, however large, is set to the nearest end; both are reported. A saved Specification value is compared with this version's table and reported where it differs by more than half a displayed step. A settings file nested more than 200 deep is refused with a message, and a Diagram Settings file naming another format is refused; a range saved with its minimum above its maximum is restored with the two
  exchanged; both are reported in the import warnings. A range typed with its minimum above its
  maximum is checked once focus leaves both boxes of its row, or when the settings are saved, even if another control was used meanwhile, so typing a range upward, minimum
  first, does not exchange the boxes while you type.
  A typed number (an Example box or F_CLK) is applied when you commit it: **Enter**, or focus
  leaving the box (Tab, or a click elsewhere). Typing, and stepping with the arrow keys,
  computes nothing until then, and a commit that leaves the value as it was computes nothing.
  A selector, a checkbox, **Reset** and **Load Example Settings** apply at once. A computation
  that runs before a typed Example value is committed (a selector, a checkbox, a copy of the
  summary, Export Results) uses the value as its box shows it, a clocked launch value at the
  grid point nearest it, the one the commit shows, so its margins are those the commit then keeps. While the page
  computes, every substituted number, margin and F_max shows **…**, the term diagram
  says *Computing…*, and so does the line beside *Timing Inequalities*; the numbers return
  when the computation finishes, for the latest input only. A copy of the summary or a click
  on a term waits for it. A diagram that cannot be drawn closes, and the advisory line names
  the inequality and the error; the page goes on computing.
  Read **17 numbered inequalities** term by term with margins, F_max and the binding
  constraint. Each column's row of numbers ends in **=** and its margin, green where it is
  positive and red where it is negative, then the leg's F_max to a thousandth of a MHz in
  parentheses (*= +6.87 ns (F<sub>MAX</sub> 13.900 MHz)*), red where it is below the Clock
  Frequency Target. The copied summary, which is plain text, writes the subscript after an
  underscore, as it writes Man_t_DD: its columns read *F_MAX (MHz)*. Each inequality is evaluated at its own
  worst PVT corner, with each device at one V_SEOS
  for its outputs and inputs alike: setup and hold for
  Manager→Peripheral, Peripheral→Manager and Peripheral A→Peripheral B (each in both launch
  forms, `t_DD` and the handover's `t_ZD`), the three **Handover Contention** inequalities
  (Manager to Peripheral, Peripheral to Manager, Peripheral to Peripheral), and the bus keeper per releasing device, its response counted from the releasing data's crossing of the Manager's V_IH / V_IL at the Manager as the Bus Keeper table measures it, a Peripheral's release counted from its own detections of the two clock edges that bound its UI. Titles name who owes what to whom — *Manager Holding for
  Peripheral*, *Peripheral A Setup for Peripheral B* — and the terms read in physical time
  order, so a row can be followed from the clock edge to the receiver's window. A crossing
  term names its pair and its edges (X_MP,rise, X_PM,rr) and not its
  early or late corner, which the term's sign gives, and keeps its fast or slow edge
  (X_PM,rf,fast). A SoundWire launch's anchor correction names the edges it is placed on
  (Man_tDD,anchor,rr, Per_tDD,anchor,fall), a SoundWire receiver's move of its t_IS or t_IH
  to the clock's slew its sampling clock edge (Per_tIS,ref,rise), and a ramp to V_OH / V_OL its edge
  (Man_tRF,DATA,rise), and none says whether it is priced on the fast data edge. The
  keeper's response, the Bus Keeper table's Man_tKeeper_Response, reads Man_tKeeper. The
  diagrams and the copied summary print the terms the same way. F_max is
  shown only where the column's margin depends on the clock rate: where its inequality holds a
  UI term at its corner, the UI or N·UI with N > 0 (the setup legs, the handover-hold and
  contention legs while a handover UI is allocated, and the keeper legs), or a Manager t_DD,
  t_ZD or t_DZ that a 2× or 4× launch places at a fraction of the UI. An inequality with
  neither, such as MP_hold at the analog launch, shows no F_max, and the copied summary reads
  '—' for it. F_max is the first failure: the lowest rate at which the
  leg fails as F_CLK rises from zero. Nothing follows the margin where the leg never fails,
  and F_max reads FAIL, *(F<sub>MAX</sub> FAIL)*, where it fails at the lowest rates. A leg whose margin scales with the UI never reads above the toggle ceiling, 1000 × 0.45 / t_RF,max (54.2
  MHz on SWI3S, from its 8.3 ns slowest edge), 0.45 being the shortest half period as a fraction of the period: there that half period holds just one
  complete edge, and above it no edge reaches V_OH / V_OL. A leg that passes up to the ceiling
  reads the ceiling, and the row's tooltip says so. Under a 2× or 4× Manager launch, F_max places each clocked Manager
  timing where the rows go when that rate is typed in: at its fraction of the UI, raised to a
  further grid point where that falls below the row's tabulated minimum. A clocked row keeps
  its fraction of the UI at every rate: its box shows where that fraction falls at the
  selected rate, past 10000 ns where a low rate puts it there, which is the value the margins
  use, and saved settings keep the fraction. A file from an earlier version that holds a row
  off the grid is read at the nearest grid point not below the row's minimum, with a warning;
  a saved fraction off the grid is read as the grid point its box shows, with a warning.
  A leg can then fail,
  pass again and fail again as the rate rises; its F_max is still the first failure, and the
  row's tooltip names the higher rates at which it passes again. On the Example column,
  PHY2/PHY2 at 12.288 MHz with 4x CLK, MP_hold fails from 12.167 MHz, its F_max and the
  binding rate the data launch selector's tooltip names, and passes again from 12.50 MHz, where its Man_t_DD,min moves from 0.25 to 0.50 UI.
  Inputs the model cannot evaluate, such as a threshold at or beyond the transmitter's rail,
  show no margins: the advisory line under the inputs names the column and the reason, and
  with the page or the diagram maximized, where the top bar is hidden, the same `No margins.
  <column>: ...` reason is shown above the results. The emptied results show the reason too. The term diagram closes when no margins can
  be computed. The binding constraint is the lowest F_max over the legs that
  bound the bus, each at its own worst corner: the three Peripheral-to-Peripheral data
  inequalities and an inequality that does not apply do not bound it. Beside the *Timing
  Inequalities* title each column shows its binding F_max and, in parentheses, the number of
  the inequality that sets it, red where below the Clock Frequency Target: *FAIL* where it
  fails at the lowest rates, and *no limit* where no bounding inequality fails at any rate.
  PHY2/PHY2 at 12.288 MHz with 4x CLK and a handover UI reads *Binding F<sub>MAX</sub> —
  Specification: FAIL (3) · Example: 12.167 MHz (3)*. Its tooltip names each inequality whole.
  Where the two columns price different terms, as when one releases by t_DZ and the other by
  an EDE Delay, the inequality shows an equation row per column, headed by the column's name
  and followed by that column's numbers; where they price the same terms the columns share one
  equation row. Every term of every row is clickable. The copied summary lists the same rows
  after its margin table, which ends at the first blank line, and a line per column naming its
  binding F_MAX and the inequality that sets it. The margin table names each
  inequality by its number and its name, the title of the heading it is under and, for a setup or
  hold inequality, its launch after a comma (*2) Manager Setup for Peripheral, t_ZD*; a
  contention or keeper inequality has no launch to add). The summary names the
  specification column 'Spec' throughout, and its last column is the right column's F_max less
  the left's ('—' where either is not a rate or is not shown).
  The line under *Timing Inequalities* reads *Click an inequality, or term, to highlight and
  draw it.*; its tooltip says how a click clears, as below.
  **Click any term** — a symbol or a substituted number — to highlight that parameter
  everywhere it acts: every inequality that reads it, both substitution rows, and its input
  row above. Click it again in the inequality drawn, or any blank space among the inequalities, to clear;
  a click on a row's margin or its F_max does nothing, so the traced term and its
  diagram stay. Several terms can be traced at once. A click on an input row's name highlights its parameter, or
  clears it, the same way. Clicking an EDE Delay row highlights the EDE release terms it sets,
  and an EDE release term highlights the EDE Delay row.
  The pane on the right opens on inequality 1) drawn whole (see below), its heading
  highlighted as a click on it leaves it, and returns to it on **Reset** and **Load Example Settings**;
  a page restored from a workspace or settings file opens on it too, since neither saves the
  diagram. The pane takes the page's width beyond what a typical inequality row needs (the
  90th-percentile row's width and 15 % more), so a row much wider than the rest runs past
  the inequalities pane's edge and is read by scrolling the pane sideways; the pane keeps a
  width you drag it to until it is closed. A long title wraps beside the ⤢ rather
  than running under it.
  A click on a term in an inequality also opens the **term diagram** on the right, which
  draws that one term to scale at each column's worst corner for its inequality: the
  signals it connects at the pin it is measured at, each row named for its signal and pin (*Clk @ Peripheral*) in the
  edge's colour (a launch shows the launcher's clock and data, a flight one signal at both
  pins), each data edge in the colour of the device driving it, at whichever pin it is seen
  (the Manager green, a Peripheral or Peripheral A orange, Peripheral B magenta, a released
  level the keeper holds dotted in the releaser's, and the undriven stretch before a turn-on
  dotted in the colour of the device that last drove the wire), each edge as its ramp model's curve, the level each end is measured at, and the
  term as a dimension in ns. A SoundWire launch and its anchor correction share one drawing,
  each on its own dimension line, headed by their total; a correction that shortens the
  launch is subtracted (−). A flight mismatch, t_PD,mis, is drawn as the clock's and the
  data's propagation from the launch, and the difference between their ends. A 20 % point is
  labelled as a percentage of the driver's V_DD. A threshold is drawn from the receiver's own
  ground, with an arrow giving it as a percentage of the receiver's V_DD; its percentage of
  the driver's is on the left. The driver's V_DD runs across the left half and the
  receiver's across the right, each labelled on its line as a percentage of nominal (to a
  tenth where it is not whole), as is a receiver's offset ground; the
  Corner line names the rows off typical, a slew row inside its range by its value (*t_RF Man CLK at 5.70 ns*) and a V_SEOS tolerance, noise or per-edge slew row inside its range by its value in % (*V_SEOS tol (δ) at 3.58 %*), and each device's V_SEOS. The diagram follows the
  inputs: an edit redraws it at the new worst corner. The
  **⤢** at the diagram's top right, or a double-click on the diagram, gives it the whole
  page with the two columns side by side; again to restore. The buttons beside the ⤢ draw
  the Specification column alone, the Example column alone, or **Both** (the default): beside
  the inequalities Both stacks the two columns and either column alone takes the pane's whole
  width; maximized, Both draws them side by side. One choice serves both views, and the
  application keeps it for the next session. The diagram draws in 2 px and 3 px strokes and regular-weight labels at full scale, the
  labels a little smaller in a narrow pane; beside the inequalities every font, stroke and
  size is drawn at 0.7 of its maximized size; its colours, lines and fonts are set in **View ▸ Diagram Colors, Lines and
  Fonts…** (below). The rows grow with the pane.
  While the diagram has the page, **←** and **→** buttons stand beside the ⤢: they, or the
  **Left** and **Right** keys, draw the previous or next inequality of the list, in its numbered
  order, whole, as a click on its row would, and clear any highlighted term. The buttons
  disable at inequality 1 and at 17 and do not wrap. The keys act while the focus is in the
  Timing page or nowhere; a list or tree elsewhere in the window keeps its arrow keys. The
  diagram's title names the inequality by its heading and, where a heading holds two launches,
  the launch: *1) Manager Setup for Peripheral, t_DD* and *2) Manager Setup for
  Peripheral, t_ZD*; a contention or keeper inequality is titled by its heading
  alone. Restoring the diagram scrolls the inequalities to the one last drawn, its heading
  washed.
  No label overlaps another or a line: each sits on its line where there is room, and
  further along it, off it, or joined to it by a thin leader line where there is not. No
  leader line crosses another while any spot, a further tier of a span label's lane or
  taller rows allows it; where none does, on a few legs with many span labels at narrow
  widths or large label fonts, two leaders can still cross. Every label lies inside its panel at
  every Diagram Settings value, the bands under the rows growing to hold larger fonts,
  arrowheads and ticks, and the diagram pane is never narrower than the widest label it
  draws.
  A click on a highlighted term in another inequality draws it there; a click on the term
  drawn, in the inequality it is drawn for, clears its highlight, and clearing the term's
  highlight clears the diagram. **Export Diagram…**, in the diagram's right-click menu and
  in **File**, writes the diagram as drawn, at the pane's width and with the columns the
  buttons beside the ⤢ choose, to a file: a png, svg or pdf typed in the name, in any case,
  picks the format (a PNG at the chosen file type's scale where that is a PNG type, else 2×);
  otherwise the save dialog's file type picks PNG (at 2×, the default, or 1×, 3× or 4× the
  pane's size), SVG or PDF (vector), and the file takes that type's extension. The Timing
  page's file dialogs, Export and Import Diagram Settings among them, start in the folder the
  last of them used and remember the one chosen. In the dark appearance, **Export
  Diagram on Light Background…** writes it in the light appearance's colours, for a white
  page. Both are greyed while no term is drawn and while the page recomputes. A file that
  cannot be written is named in a message. The diagram draws every term of every inequality. A driver's trace is solid while it drives and dotted while it is high-Z: after a release, and before a turn-on (t_ZD), which leaves high-Z. An EDE Delay runs from its ramp's 80 % point, drawn as a level line. A keeper's response runs from the data's crossing of the keeper's threshold at the Manager, drawn as a threshold line: the Manager's V_IH,max / V_IL,min, or a SoundWire Manager's V_TH_Keeper,max / V_TL_Keeper,min. A Peripheral's data is drawn at both pins, the flight between them a guide. A contention inequality is drawn at both devices' pins, its margin at the releaser's. On P→M and P→P contention the acquirer sits at the Manager's end of the bus and the releaser one t_PD from it: the clock reaches the releaser a t_PD after the acquirer, and the acquirer's drive reaches the releaser's pin a t_PD after its own less the trace mismatch, which it draws as its own term, from a dot one t_PD on back to the acquirer's 20 % point, so the two flights net to zero but for it, as the Corner line says wherever a flight is drawn. Contention carries no data crossing, so the releaser's last bit is held at the level opposite the acquirer's first edge (low with the acquirer rising, the usual case; high where that edge falls); an EndDriveEarly releaser is drawn on the edge its ramp is priced on, which on an exponential ramp with V_OH + V_OL other than 1 is the slower of the two. The margin is named margin on every inequality, green where it is a gap and red where it is negative.
  A click on an inequality's **heading or equation**, off its terms (on its number, an
  operator or the ≥ 0), draws the **whole inequality** in the same pane, titled with its
  number and its heading as the inequalities show them (*1) Manager Setup for
  Peripheral*): every term on one time axis, the Specification column over the Example one (side by side when the diagram is
  maximized, the two panels one height with their rows, chains and time axes level), each at
  its worst corner. A heading draws its first inequality, and is
  highlighted while an inequality under it is drawn whole. A second click
  on the same inequality, or a click in blank space among the inequalities, closes it; a click
  on a term draws that term, as before. Each column is headed by its numbers in the order the
  inequality is written, ending in the margin. Every inequality can be drawn whole.
  It draws the signals at the pin the inequality is checked at, last, and at another pin only
  where a term is measured there: for Manager setup and hold, Data and Clk @ Peripheral, and
  on their handover inequalities the Manager's pins above them, where the turn-on leaves
  high-Z; for Peripheral-to-Manager, the Peripheral's pins, where it detects the clock and
  launches, above the Manager's; for Peripheral A to Peripheral B, A's pins above B's; for
  contention, the acquirer's pins above the releaser's, but Peripheral-to-Manager contention
  at the Peripheral alone and Peripheral-to-Peripheral contention at Peripheral A alone,
  where it starts: the acquirer's chain moved there by the clock's flight, which its drive's
  flight back cancels but for the trace mismatch, its own span, as the footnote says, with the
  acquirer's release-to-turn-on gap at its own pin the margin less
  2·(t<sub>PD</sub> − t<sub>PD,mis</sub>); on Peripheral-to-Peripheral contention B's
  detection of the clock is a point on no waveform, and its handover UIs, counted at B, are
  drawn on A's clock edges; for the bus keeper, the releaser's pins: the Manager's, or the
  Peripheral's alone when it releases, the keeper's threshold crossing, its response and the
  release as the Manager sees it moved back there by the data's flight, which the release's
  flight equals, so they lie on the Peripheral's data, as the footnote says, the keeper
  acting at the Manager a flight later. Each row shows the GND and V_DD of the device
  receiving there, or of the device at its pin where nothing is received, labelled with the
  device and the rail's offset from nominal, a ground offset against the driving device's
  ground. Each point a term starts or ends on is a dot, its level a short line at that edge
  alone: a 20 % or 80 % point as a percentage of the driver's V_DD, a threshold by its bound
  (the keeper's among them); a release carries its tick. Under the rows two chains of spans
  run from one start to one end: the terms added on the upper chain, the terms subtracted on
  the lower, which ends in the margin, each span labelled with its term and length, a
  crossing by its pair with the lane in the subscript (X<sub>MP,CLK</sub>, X<sub>PM,DATA</sub>,
  X<sub>MP,B,CLK</sub> for B's detection), as in the term diagram. A label sits over a
  guide or another line only where no spot clear of them is free: a span's label sits over its span, or just past one of its ends
  where it lies over no other span of its chain, and where neither has room it sits nearby,
  joined to the middle of its span by a thin leader ending in a small arrowhead. A dotted
  guide drops to the chains from each point drawn on a waveform; a point on no waveform, such
  as a joint between two spans, has no guide, its time read from the spans. A span that runs
  back in time (the
  flight mismatch on hold, a term of the wrong sign such as a negative setup time, a negative
  margin) is drawn half a line under its chain; the margin is drawn heavier, green or red,
  named margin on every inequality, also where it is negative, with an
  arrowhead the way it runs. A
  handover's UIs are counted at the pin of the device that launches after them. Every pin
  draws every edge the clock makes in the panel's time span, a flight later at the far pin,
  the edges that carry no term with no point or level on them. On Peripheral-to-Peripheral the gathered
  clock term is drawn as its two detections, A's at A and B's at B, which together are the
  term's value; a Peripheral-releasing keeper's, of its two edges, as one detection on each.
  The worst corners are a footnote. Export Diagram writes the whole
  inequality the same way, the file named for the inequality.
  The bar at the top, which does not scroll, spans the page: the **Manager** spec source
  over the **Peripheral** one, each with its **ramp model** beside it (and the SoundWire
  system size under them while a side is SoundWire), then the data launch with *Manager
  forces keeper*, *Peripheral Placement* with *Handover UI*, and F_CLK, packed beside the spec
  sources and, on a narrower window, onto rows under them. **Reset**, **Save Example
  Settings**, **Load Example Settings** and **Export Results…** sit at the right of the page
  title's row, and the title's tooltip names the selected bus. Below
  it scroll the **Timing Inequalities** and the parameter sections, each titled inside its
  box: RX Thresholds, RX Timing, TX Timing, Handover Timing, **Rise/Fall Times** (the t_RF
  lanes and the per-edge slew) and **System Properties** (V_SEOS tolerance, V_noise, bus
  length and length mismatch). The **⤢** beside *Timing Inequalities*, a double-click on that
  title or **View ▸ Maximize Pane** (⌘⇧M) hides the top bar, so the inequalities, and the
  parameter sections below them, scroll in the whole page; the same again brings it back.
  While the term diagram has the page, **View ▸ Maximize Pane** puts the diagram back.
- **Analysis** — confirm it works. Decode a captured PHY1/PHY2 (forwarded-clock) or
  PHY3/DLV (recovered-clock) bus and explore it in the linked panes below. With nothing
  open the panes are empty, and the Commands and signal panes say so; **File ▸ Open Capture…** opens a capture, and
  **File ▸ Open Demo Capture** decodes a synthetic one to explore, laid out by the
  workspace bundled with it (see **Menus**).

A slim **status bar** along the bottom says what the window just did: a file opened as a
Link, an offset set, a filter that found nothing.

All Analysis panes share **one playhead**, the current instant: selecting a command, clicking
the grid or a waveform, scrubbing the timeline, or picking a symbol moves the playhead, and
every pane follows. **Cursors** are marks you place at the playhead (⌘B) to measure between
(see **Cursors** below).

## Analysis panes

**Tabbed panes** — Registers, Statistics and Cursors on the right; Bus Grid, Capture, CDS,
Audio, Samples and Timing below — show their group's tabs in the title row, where the pane's
title would be: the selected tab names the pane in front, and a click on another brings that
one forward. A pane alone in its area, docked apart or floating, shows its title instead.

**Maximize a pane** to give it the whole window: click in it and press **⌘⇧M** (Ctrl+Shift+M
on Windows and Linux), or use **View ▸ Maximize Pane**, the **⤢** button at the right of its
title bar, or a double-click on the title bar (the Commands table's title too). Every other
pane and the Commands table are hidden; the Commands table can be the maximized pane too.
The Timeline is not maximized: it has no ⤢, and with it selected the key only says so in the
status bar. The panes read by moving through time (Commands, Registers, Bus Grid, CDS and
Samples) keep the **Timeline** above them, at its height, to navigate with; Audio, Capture,
Timing, Statistics and Cursors take the whole window, since the first three have time axes
of their own. A closed Timeline stays closed. The same key, button or double-click (or
**View ▸ Restore Panes**) puts every pane back as it was: sizes, tab groups and floating
panes, with the pane you maximized in front of its tab group and still holding the keyboard
focus, so the key toggles that same pane. Showing, hiding or closing a pane, adding or
removing a Link, leaving the Bus Analyzer or opening a workspace puts them back first, and a
workspace saved meanwhile keeps the arrangement they return to. A double-click on a title bar
never floats a pane; a pane is floated out of the window by dragging its title bar. The
maximized pane cannot be dragged out of the window; made floating, it puts the panes back.

### Commands
One row per decoded Command Transport command. Columns: **Row** (the bus row of the
command's opening SPM comma), **ΔRows**, **Time (µs)**, **ΔTime (µs)**, PhaseID, Devices,
Packet Length, Opcode, Address, **Register** (address resolved to register/field names, e.g.
`SLC.NumColumns`, with symbolic enums), Data, Group Mask, CRC, **Response**. Time (µs),
PhaseID, Opcode, Address, Register, Data and Response are shown by default, each at a fixed
default width; Row, ΔRows, ΔTime (µs), Devices, Packet Length, Group Mask and CRC are hidden
until shown from the header's right-click menu, and a column shown for the first time is
fitted to its contents. Responses
decode to symbolic names labelled peripheral vs manager (`Periph: WRITE_OK`,
`Mgr: CONFIRM_COMMIT`); a Ping breaks out per device, collapsing runs into ranges.
CRC errors, empty masks, error responses, and an **EnableCh _CURR write while the
port's Interval ≠ 1 Row** (a protocol violation — a direct write to the committed
channel-enable rank is only safe when every row transports) are highlighted, and the
**Errors Only** filter agrees with the shading. Where an imported Visualizer CSV is the
register state the capture starts from (Decode ▸ Import Visualizer CSV, below), these checks
read the port's state from the CSV's registers with the capture's writes on top; elsewhere,
including a region the CSV is imported into alone, from the capture's writes.
Filtering is in **Commands ▸ Filter** (expression search with `and`/`or`/parens; words with
no operator between them are one phrase, and `and`/`or` count only as whole words set off by
spaces or parentheses; an operator with nothing after it (`write or`) is ignored, and a `)`
with no matching `(` is ignored; parentheses nest at most 32 deep and an expression holds at
most 256 terms: a longer one is refused with a message and the filter in use stays, and a
saved one is shown, not applied, and saved back as it was; in All Links the filter matches the global time shown in the Time column;
multi-select Commands / Devices / Groups; Errors Only). The Commands list has quick picks
with keys: **All** (⌘4), **None** (⌘5: nothing, to tick kinds one by one), **All excl.
Ping** (⌘6) and **Commit** (⌘7: the SSCR / DSCR sync-point commits and the Commit Point
rows where each takes effect). Right-click the header to
show/hide columns. **ΔRows** and **ΔTime (µs)** are counted from the row above as the table
shows it, filtered and sorted. Filtered to one command kind
they read that kind's spacing; in All Links, ΔRows is blank between two Links' rows (each
Link counts its own rows) while ΔTime is on the shared timeline. Because they count from the
row above, the two delta columns are not a sort key: clicking either header
leaves the table's sort unchanged. Which columns are shown is
kept across Link switches and saved in the workspace; a column the workspace does not record
takes its default. **Commands ▸ Next / Previous SSCR/DSCR Commit** (⌘> / ⌘<)
jump the playhead between the sync-point commits where the config takes effect; with no
commit after (or before) the playhead it stays where it is.

### Registers
Per-device register state as-of the playhead: SLC, CDS, each active data-port block, the
active PHY, and any imported peripheral (vendor) registers. A block shows one register per
address: where a register map lists several at one address, the one the address decodes as.
Values are coloured by
**provenance** (inline key): Cold Reset / Bus Write / Bus Read / CSV Import / Manual
Edit. A field list wider than the Fields column is cut with an ellipsis; hover the cell to
read it in full. Dual-ranked registers show a staged **(NEXT)** row and a committed **(CURR)**
peer. **The key is also a filter:** click an entry (or Tab to it and press Space or
Enter) to hide or show the registers whose value came from it; hidden entries grey out,
and the tooltip says which state an entry is in. Turn **Cold Reset** off to see only the
registers something has set. NEXT and CURR rows are filtered each on its own provenance,
and a block with nothing left to show is hidden; if nothing at all is left, the pane says
so. Starting or changing the filter opens the blocks with registers to show (except
Peripheral Registers, which can be long); after that, blocks stay as you open or close
them, and showing every category again gives back the blocks you had open, with the
changes you made while filtering. The filter stays across playhead moves and is saved in the
workspace, as are the column widths (by column name; a workspace without them opens at the
default widths). **What-if editing:** right-click (or double-click) a register → *Edit fields…*
(dropdowns for enums, bounded number boxes otherwise) or *Force value…* (raw byte).
*Force value…* takes a whole number 0..255 in decimal, or with a 0x, 0o or 0b prefix in hex, octal or binary (0xFF); hex without the prefix (FF), `_` and non-ASCII digits are refused. Anything else is
refused with a message and the prompt opens again with what you typed; nothing is changed
until a value reads or you cancel.
The edit re-decodes so grid, registers, and audio all reflect it; *Clear all manual
edits* reverts. A dual-ranked write takes effect at its **commit**, not where it was seen.

A change that re-decodes runs in the background. While a re-decode runs or waits, a dialog or
export that reads the decode (the register edit, Force Column Count, Import Visualizer CSV,
Scramblers, Devices, the Audio, Commands, Bus Grid and Capture exports, Open in Visualizer,
Filter & Gain) opens when it lands, and the status line says so; it acts on the Link and the
playhead position it was asked at. Changes, Save Workspace, dialogs and exports take effect
in the order they were asked, so a workspace saved while a re-decode runs is written when it
lands and holds the change that re-decode makes; a change the re-decode refuses is not saved.
Moving the playhead, or the Audio selection or window during an SSP
step, while a re-decode runs is kept when it lands. The status line holds the last re-decode's
message once, after any message of your own.
**History:** right-click a register → *History…* lists every write and read of it on the
Link the Registers pane shows, in capture order: the time and bus row, the access, the byte
value it carried, whether the register model applied it, and what went wrong if anything did
(a CRC error, WRITE_FAILED or READ_FAILED, an error token, no response). Failed attempts are
tinted and can be shown alone. Double-clicking a row puts the playhead on that command's Row
Sync Point on the History window's Link, the same place selecting the command in Commands
puts it. An open History window follows a re-decode of its Link and lists the accesses of the
new decode. A CRC-valid write is applied even when the device answered WRITE_FAILED, as the bus
carried the value; both facts are shown. A failed read returns no data, so it is matched at its own start
address. A deferred read's ReadData that failed or got no answer carries no address; it is
listed under the address of the device's deferred ReadA32. On a dual-ranked register's (CURR)
row, History also lists the writes and reads of its (NEXT) register, marked NEXT, and each
Commit to the device that covers the register's commit group, with the staged value it
promotes: a value reaches the CURR register that way or by a write to the CURR address
itself. A write to a read-only register is listed, not applied, with the status "read-only register: no effect", and the command table flags it as a programming error. An SSPA, SSCR or DSCR whose Row_Delay is outside 14..15 (Section 9.1.13) names no SSP row: the command table flags it as a programming error, and it commits nothing and re-anchors no port, in the decode, the Bus Grid and the Registers pane. A write to a register with write-1-to-clear bits clears each bit it writes 1 and keeps each it writes 0; its access reads "Write (cleared by write)". A data
port's commit group is its CommitGroupMemb as the bus left it before that Commit. A Commit
promotes the devices its device mask selects, none when the mask is 0 (Section 8.1.1.5.1,
the "Commit Phase for SSCR and DSCR Commands" table), in History and in the Registers pane
alike. A write must select exactly one device: History lists a write whose device mask
selects more than one, marks it not applied and names the mask error, and the Registers
pane ignores it. A write to a (CURR) register sets its (NEXT) register too, so a (NEXT)
row's History also lists the writes to its (CURR) register, marked CURR. After a later
Cold Start's Bus Reset, staged values and commit-group membership are back at their reset
values, so a Commit after the reset promotes only what was written since it. The window
closes when its Link is removed or a new capture replaces the analysis.

### Bus Grid
The 2D Rows×Columns bus laid out like the Visualizer, as-of the playhead; it fills in as
config is written, and per-section geometry follows a mid-stream reconfiguration. Data
cells are coloured per **(device, data-port)** with channel labels and sample-start
markers; guard/tail/TxPresent/DRQ slots are labelled; a legend keys the ports and
slots. Rows are 0-based. **Rows To Draw** sets the grid height.

Each swatch in the colour key is as wide as its label, so a data port you have named
(Audio ▸ right-click a channel ▸ **Rename…**) reads in full.

**Click a data-port swatch** in the colour key to choose what that port's cell labels
show — **Sample**, **Channel**, **Bit**, in any combination (the same fields, and the
same flags, as the Visualizer's port Display Options). The default is Channel|Bit, which
hides the sample index: a port carrying several samples per row draws every cell as
`C0B0`. Turning Sample on separates them (`S0C0`, `S1C0`). Tick **Apply to every data
port** to set them all at once. It only changes labels — no re-decode — and the choice
is saved in the workspace.

**Show Toggles** replaces the layout with the **TX map** — a raster marking every UI
that carried a data-line transition (green `TX`). It needs no decoded config or CSV,
so it shows *where data is on the wire* on a raw capture: idle columns stay blank,
transporting columns fill, an interval/skipping port shows row-periodic gaps. It draws one
config region at a time, in that region's columns: the region under the cursor, or the
operational one when the cursor is before audio. Scroll (bar or wheel) moves the window across
that region's rows, and Show Toggles opens at the cursor's row. **Persistence On** collapses
the drawn rows into one slice — a column fills if it *ever* toggled within them — so
active columns read as solid bars. In a cold-start's pre-audio bring-up region (before a
PHY is selected) the TX map, like the config layout, shows **No PHY Selected** — there is
no audio-mode column structure on the wire there yet. Where the Link went inactive before a
later bring-up (its clock stopped), both read **Link Inactive**.

### Audio
One stacked waveform per **(device, data-port, channel)**, from a min/max pyramid so
pan/zoom stays fast over millions of samples. **Zoomed in until the samples are a few pixels
apart, a track shows the samples themselves**: a stem from zero to each value with a dot on
it, at the time the sample arrived on the bus; zoomed out again it is the line through them.
A **PDM** port (1-bit sample size) is
decoded from its bipolar density stream to PCM. Each stream has its Bus Grid hue, in a
deeper shade on the light theme so the line stays readable. Channel checkboxes
(colour-matched to each waveform, in a shade of its colour that reads on the list where the
colour itself would not) show/hide tracks without resetting zoom (with every channel hidden,
or no audio decoded, the pane says why); the list is as
wide as its longest entry, drag the splitter beside it to resize it, and a workspace's saved
width applies. **Right-click a
checkbox ▸ Color…** to pick that data port's colour, for all its channels, for this Link in
the current theme (it follows into the Capture overlay and the Samples Port column, and is
saved in the workspace), or **Reset Color** to go back to the palette (**View ▸ Waveform Colors and Line Weight…** sets the
palettes and how thick the lines are drawn); the Y axis reads -1, 0, +1 at full scale, and
the extremes of what is shown under **Vertical Zoom In**; a playhead line tracks the shared
playhead. **Click a waveform to seek**; **▶ Play** plays the selected data ports to the
system output: one port plays at the chosen bit depth and its decimation target, and several
are mixed to mono at 48 kHz, each attenuated by 1/N, always at 16 bits. A port that starts
after the playhead starts playing at its own start time. **Pause** leaves the playhead where it is, and Play resumes from there. At the
end of the clip, and on **■ Stop**, the playhead returns to where Play started; Stop with the
playhead already there takes it to the start of the audio. **Jog < / >** page one screen. Output device, bit depth, and per-port
decimation are in the **Audio menu**.

**Right-click a checkbox ▸ Rename…** names that data port, for example `Mic L`. The name
replaces "Dev1 DP2" in the channel list (the numbers stay in its tooltip and in the track
titles), the Samples Port column and filter, the Capture legend, the Bus Grid's colour key,
the Audio menus, the Filter & Gain and **Audio ▸ Export…** dialogs and the Timing pane's driver
filter. An empty name goes back to the numbers. The name is the Link's and is saved in the
workspace; it changes labels only, so nothing is re-decoded.

**Waveform or spectrogram, per channel.** Right-click a checkbox ▸ **Spectrogram** draws
that channel as a spectrogram (time across, frequency up to the stream's Nyquist, level as
colour from −120 to 0 dBFS); **Waveform** goes back. It shares the waveform's zoom, playhead,
cursors and click-to-seek, and the tooltip adds the frequency under the pointer. The
**frame** sizes under Spectrogram (256, 512, 1024, 2048 points; 1024 by default) trade time
for frequency: each column is a Blackman-Harris-windowed FFT of one frame centred on it, so a
full-scale tone's leakage is under −90 dB beyond 5 bins and under −98 dB beyond 10 at any
frequency, and a click shows from half a frame before it, ±2.7 ms at 256 points and 48 kHz, with 188 Hz bins; ±10.7 ms at
1024 with 47 Hz bins. Each menu item says what its size gives at that channel's rate. Zoomed
far out a frame is taken per column, so a click between two frames shows once you zoom in.
The choice and the frame are part of the Link's Audio view.

**As Transported or Evenly Spaced, per stream.** A stream carried by Payload Interval Skipping
(44.1 kHz over 48 kHz rows: 147 samples in every 160 intervals) arrives in steps and skips, and
drawn where each sample arrived a sine looks lumpy. Right-click its checkbox ▸ **Evenly
Spaced** draws each run of samples evenly from its first to its last, the stream's average
rate, as a receiver plays it, and a spectrogram lane shows the clean spectrum of the samples.
As Transported, the spectrogram is of the signal as transported (each sample held until the
next), so the skip pattern shows as spurs. A real gap in transport still breaks the line: a
transport gap is a step that skips more than twice the stream's usual transport spacing, or
across which time passes with no transport; samples carried in one interval are never a gap
by their spacing. A flow-controlled port declines transport opportunities while its source
has nothing to send, so there a gap is a step longer than 32 times the stream's average step,
and every such gap is a dropout: a source's pause that long, a clock stop or lost samples
alike. A shorter loss is not read: on a steady source, a loss of about 30 samples or fewer
reads as transport, inside a run. A stream with no verified rate, and every
flow-controlled one, is measured over the runs between its gaps, so a source delivered in
packets that pause that long reads at its burst rate, each pause a dropout: an 8 kHz source in
10 ms packets on a 96 kHz port reads about 96 kHz; where a short dropout
cannot be told from the stream's schedule, or a flow-controlled port's steps are read as
dropouts, the import warning says so and counts them. On a port that is not
flow-controlled, a stretch of more than sixteen intervals read at a longer row period that the
capture then leaves again is an import warning naming the stretch, in capture samples, and its
two periods: it may be a run of clock stops read as a change of period, so its gaps and measured
rate there may be wrong. **As Transported** goes back. It is offered only for a stream
whose samples arrive unevenly (a flow-controlled port is already evenly spaced within each run between gaps), is kept per
Link through a re-decode, and is saved in the workspace. The Samples pane always shows the
transported times.

**Right-click a checkbox ▸ Filter & Gain…**, or **Audio ▸ Filter & Gain ▸** a stream,
filters and amplifies one stream, all its channels, to make a glitch stand out: a click or a dropout is often lost under a large
low-frequency signal or too quiet to see. The dialog has:

- **DC blocker**: a 2nd-order Butterworth high-pass at a fixed 1 Hz corner, zero phase. It
  removes a PDM mic's density bias or a PCM stream's offset, including one that drifts. Off,
  the waveform shows what is on the wire: a constant all-ones PDM stream reads full scale.
- **High-pass filter**: a 4th-order Butterworth applied forward and backward (zero phase,
  like SciPy's `filtfilt`), so a click stays where it happened. The corner runs from 1 Hz to
  20 kHz, or to just under half the stream's sample rate.
- **Amplification (dB)** and **New Peak Amplitude (dB)** are one number seen two ways. The
  peak is measured after the DC blocker and the high-pass, and the gain opens at the value
  that brings it to 0 dBFS; until you edit the gain it keeps doing that as they change. A
  New Peak you type sets the gain rounded down to 0.1 dB, so the peak never ends above the
  value typed, and the field keeps your text as you type it.
- **Allow clipping**: without it, a gain that would take the peak above 0 dB cannot be
  applied. With it, samples past full scale saturate, as a DAC would.
- **Preview** shows the result in the waveform; **Cancel** puts back what was there, and
  **Apply** keeps it. **Revert**, offered when the stream has a setting, removes it and
  returns the decoded samples exactly.

A processed stream's checkboxes carry an asterisk (the setting is in their tooltip) and its
tracks' titles name it. Exported files are WAVE_FORMAT_EXTENSIBLE integer PCM in a 16-, 24- or 32-bit container; the stream's sample size is the valid-bits field and each sample is left-justified in the container, so a stream narrower than its container (a 20-bit stream in a 24-bit file) still reads at full scale in a WAV editor. **Export Audio** asks before replacing WAV files that already exist in the
chosen folder. A typed resample rate must be 1 kHz or more and no
higher than the larger of 768 kHz and the stream's own rate. A resample whose rate ratio
reduces to a denominator of 1024 or less (96 kHz or 192 kHz to 44.1 kHz) is exact; a ratio
past that is approximated, so the audio runs slightly off the rate the file gives (about
100 parts per million slow for 3.072 MHz PDM to 44.1 kHz). A unit always wins ("32000 Hz",
"22.05 kHz", "48k"). A number with no unit is in kHz below 1000 ("48" is 48 kHz, "44.1" is
44.1 kHz) and in Hz from 1000 up ("32000"). The dialog names the stream whose rate it cannot
use and exports nothing. A stream whose sample rate is unknown (listed as 48.0 kHz (assumed)) plays and
exports at 48 kHz, and is resampled from 48 kHz; the completion box, or for Play the status
bar, names each such stream. Playback and **Audio ▸ Export…** use the processed samples; the
**Samples** table keeps the decoded bus values. The setting belongs to the Link, survives a re-decode,
and is saved in the workspace. A filter cannot know the signal beyond the capture, so a
stream that starts or ends far from its own level shows the filter's edge response over the
first and last few periods of the corner frequency; a transport gap, where the stream is
joined across missing samples, shows the same.

### CDS
The Control Data Stream as classified 8b/10b symbols: **Row**, **Time (µs)**, codeword,
**Disp** (the codeword's own disparity: −2, 0 or +2), **RD**
(running disparity; `!` = violation; `?` = not yet known in this window, or not a legal codeword), Kind (comma / robust-token / D-code / K-code /
NO_RESPONSE, colour-coded), decoded value, and **Meaning** (the symbol's role in its
Command Transport phase — `PhaseID: WRITE`, `Address[31:24]`, `Manager_CRC16_H`).
Follows the playhead via windowed re-decode; selecting a command scrolls its comma to the
top. **Scroll up** to decode-and-prepend earlier history across config sections. A capture
with no CDS symbol decoded says so over the empty table.
The pane frames the CDS with **Devices ▸ Hub Depths…**, as the Commands table does. A
device N hubs deep has its response token read 2·N CDS bits later, so its Ping status, Write
or Commit response slot shows the token the Commands table reports.

### Samples
Each reconstructed audio sample as a row: its **MSB** bus row, Time, the port that
carried it, and the value in binary / hex / signed decimal. Windowed around the playhead;
click a row to seek. Filter by **data port** and **channel** (multi-select) and by a
**value predicate** (e.g. `Decimal ≤ 0`). Binary is grouped in fours from the least
significant bit, matching the Hex digits; the value filter takes decimal (leading zeros
allowed) or a `0x`/`0o`/`0b` prefix, and a value that does not parse is outlined in red and
not applied.

### Capture
The two physical link lines (DP, DN) as digital waveforms, straight from the capture's
edges — no protocol interpretation. Overlays: **Row Sync Point** markers (**Show RSP
Markers**; the rising clock edge opening each Column 0), **Commit** sync points (gold), and
colour-coded **per-bit sample points** per active data-port channel (**Show Samples**).
**Hide Clock** drops the forwarded-clock trace and rescales the data to fill; it is kept per
Link and saved with the workspace; **Hide
Legend** hides the key. **Jog < / >** page one screen. **Row Zoom** snaps to two rows of
Row-Sync edges and **Reset Zoom** shows the whole capture; max zoom-in is ~1 UI.

### Timing
Measured bus **setup/hold** margins straight from the raw clock/data edges (no decode).
Two log-scaled histograms meet at the sample point — **setup** on the left, **hold** on
the right, in bars of whole sample periods — with every data transition split into the four **clock-edge polarity × data
direction** flavours (DDR samples both edges); click a colour-key entry to hide/show a
flavour. A pane with nothing to draw (no timing, every flavour hidden, a filter that leaves
no transition, every flavour that has data hidden, or every margin zero) says why. A **filter** narrows the transitions to any mix of drivers (Manager /
peripheral), data ports, or columns (CDS / Column 0 is included by default; **All excl. CDS** removes it). When a commit
changes the bus clock rate mid-capture (e.g. `2-col → 16-col`) a **region** selector scopes
the measurement to one rate. Each region is named by its column count, numbered when the
count repeats (`16-col 2`), or by the name you gave it, with its time span; the selector
follows the playhead: moving it into another region selects that region (a playhead in the
link control or a clock stop leaves the selection as it is).
**Scroll over either histogram** to zoom that side's margin axis on its own: 0, the sample
point, stays at the join, and the side is binned anew over what it shows, down to four
sample periods. **Reset Zoom** shows both sides whole; another region shows whole too.
**View Worst UI** moves the playhead to the tightest transitions so you can inspect them in
Capture. The plot aggregates the region — it has no playhead of its own.

### Statistics
Derived metrics: clock / row rate, per-dataport SSP intervals and bandwidth, the
bus-config segment summary, and link `PM_Action` events.

Rows are grouped into collapsible sections (Link Control / Regions / Commands / Devices /
Peripheral Reports / Data Ports; Peripheral Reports holds what each device reports about itself) — click a section title to fold it. A capture whose Link is brought up again lists
each later bring-up below the first as a `Bring-up N` row (its sequence and the time its
strip begins), followed by that bring-up's Sequence, Selected PHY, Safe-Lock and section
5.2.3 timing rows, indented. The timing rows include Man_tPhyStart, the span from the PhyStart falling edge to the first edge of audio mode, flagged against 64–96 µs; it is not listed when the capture ends before that edge, nor on PHY3 (DLV), where that edge is a Row Sync. **Regions** lists each config region as `Region N`, counted from
1, with its name (`16-col 2`, or the name you gave it) and its clock, UI and row rates. A
region starts at its first row's Row Sync Point: the clock edge before that row's Column 0 on
PHY1 and PHY2, the recovered Row Sync on PHY3. When
the playhead enters another region, or the Statistics tab is raised, that region's row is
selected at the top of the pane (the Regions title, when the section is folded). In **Commands**, each command kind is itself
expandable: click it for the breakdown.

- **Ping** — per peripheral, how many of each response state: `PING_ATTACHED`,
  `PING_ATTACHED_BUSY`, `PING_ALERT`, `PING_ALERT_BUSY`, `NO_RESPONSE`. A device that
  never answered collapses to a single `NO_RESPONSE` line.
- **Reads / Writes** — per device: how many commands, how many **bytes** read or
  written (counted from the payload actually on the wire, so a failed read, or a deferred
  read whose delivery is missing, contributes none; a delivered deferred read counts its
  bytes on the read that requested them), and an error count where there are any.

**Devices** has one row per device that answers the Link's Pings, is addressed by a command
or carries a data port: `Device N`, its command count and the name you gave it. Click it for
its Ping responses and alerts, the commands addressed to it by kind (a command addressed to
several devices counts on each), the bytes read and written, its errors by kind (a Ping's
error response on the device that gave it), reply-CRC failures, reported faults, the SSPs
that targeted it and its data ports. A **Manager** row lists the Manager's own data ports.

Folds are remembered, so a playhead move or a re-decode doesn't collapse what you opened.

### Cursors
The user's **paired-cursor measurements** (distinct from Statistics, which is
whole-capture facts). One row per cursor pair (A, B, …) — the two members and their
**delta** (rows / time) — with each row's text coloured to match its timeline marker.
Click a row to move the playhead to that row's cursor (the A1-A2 row goes to A1). Place and step cursors with
⌘B / ⌘] / ⌘[ (**Cursors ▸ Toggle Cursor at Playhead / Next Cursor / Previous Cursor**);
pairs form as you add the second mark of a letter. **Locate Sub-Capture** (below) also
places cursors, one per match.

### Sub-capture search
Locate Sub-Capture compares PHY1 and PHY2 captures; a PHY3 (DLV) capture, as main or sub,
is refused with a message, because its data line is the complement of its clock: one whose
bring-up names PHY3, and one whose channels form a pair over its first stretch of audio mode
(an edge of one line within an eighth of the edge spacing of an edge of the other, at opposite
levels), wherever an odd edge or a bring-up lies. It is refused while a capture is still
being decoded.

**File ▸ Locate Sub-Capture…** finds every place a smaller reference capture
recurs in the open one and places a cursor at each, labelled `Sub i/N` with its score. It reads the reference file behind the progress dialog ("Reading the reference capture…"), then searches; a file that cannot be read is reported as Locate failed. Pick the reference file(s) — any
format Open Capture accepts, selecting **both** files together for a `.bin` or `.wfm`
pair. A short form of the Open Capture page follows (*Locate Sub-Capture: the reference*):
pick the reference's clock and data, and optionally a window of it, then **Search**.
Matching is **sample-rate independent**: it compares the data bits at each clock edge, of
which at most 2 % may differ, and the clock's timing, which must agree gap for gap within one
sample of each capture plus a jitter allowance of one sample of the lower-rate capture on each
edge, with the same data activity inside each gap (a data edge within that allowance of a
clock edge may count on either side of it, as two captures at different rates or phases place
it). So a clock stop, a data glitch between the sub's first and last clock edges further than
twice that allowance from every clock edge, and a change of UI or duty of more than about eight samples of the lower-rate
capture per clock phase are no match, and only genuine occurrences are reported; it also retries with clock/data swapped in case the reference
was captured with the opposite orientation. When nothing clears the bar, it still
places a cursor on the single best candidate and reports its score, so you can judge how close it
came. At most 64 matches are marked. When the capture holds more, the box and the status bar say how many were found ("at least" when the search stopped collecting hits) and how many are marked. The search runs off the UI thread with a progress dialog. The matches' cursors are placed
on the Link that holds the searched capture when the search finishes. If that capture was
replaced while the search ran, the results are discarded and the status bar says so.

### Timeline
A strip across the whole capture: command marks coloured by kind, translucent
**bus-config bands** by column count (so a `2-col → 8-col` cold-start reconfiguration is
visible at a glance), and the playhead. Click to seek; scroll up/down to zoom, left/right
to pan. With the timeline focused, ← / → step the playhead to the previous / next command
the Commands filter shows and ⌘← / ⌘→ to the previous / next SSCR/DSCR commit.
**Cursors** (⌘B / ⌘] / ⌘[) mark and step through points. **Right-click a
bus-config band ▸ Rename…** to name that region, for example `Playback`: the band then
reads `Playback · 8-col`. A column count that more than one region has is numbered, from 1
across the capture (`16-col 1`, `16-col 2`), in the timeline, the Timing pane's region
selector, Statistics and the Decode dialogs; a region you named shows your name there instead,
and the other regions keep their numbers. An empty name clears it; the name is the Link's and is saved in the
workspace. Like a pinned column count it belongs to the region's number, so a re-decode that
changes which regions exist can leave it on a different one.

**A Link that goes inactive and is brought up again.** When the clock stops (for over 1 ms)
and a new start sequence follows, each bring-up is found, after audio mode of any length and
in a capture that starts in audio mode as well, with its link control on either channel, and the decode starts again where its audio begins, in a new config region
labelled by that PHY (e.g. `PHY2 Safe-Lock-2`), whether a Cold or a Warm Start opened it. A
Cold Start is framed at the selected PHY's Safe-Lock column count. A Warm Start runs no
Safe-Lock rows: it is framed at the column count, and on PHY3 the CDS column, committed before
the clock stopped (a commit whose SSP row had not begun when the clock stopped takes effect at
the stop, and the command's effective row is the restart's first row; one whose SSP row had
begun took effect there, and the restart opens the row after it), or, when the capture holds no committed
column count, at the count before the stop, with an import note. Nothing is
decoded while the Link is inactive. A **Cold Start** resets the bus: from its Bus Reset the
registers read their reset values, so the Registers and Bus Grid panes show only what is
configured after it. A **Warm Start** keeps the registers, and the data ports carry on. The
Timeline draws the stopped stretch as an **Idle** band followed by the new bring-up's phases;
the Bus Grid reads **Link Inactive** in the stopped stretch, then **No PHY Selected** through a
Cold Start's sequence or **PHY2 Reused** (the PHY named) through a Warm Start's. The Registers
pane marks the PHY of the bring-up at the playhead. An imported config CSV supplies the data
ports through every bring-up, in the rows framed at its column count; the bring-up's Safe-Lock
count and the commits on the wire set the geometry, with a CSV as without one. On a PHY3/DLV capture the recovered clock locks again
at each bring-up's first Row Sync, so it restarts the same way (e.g. `PHY3 Safe-Lock-4`). A
PHY3 capture that starts mid-stream and is later brought up again decodes as a DLV pair up
to the stop, and the restarted Link from its bring-up. A
bring-up that switches between the forwarded clock (PHY1, PHY2) and DLV is not followed:
the decode runs on through it, it is not drawn, and an import note names it. A capture that
starts or ends inside a start sequence reports no PHY, timing or audio start that the capture
does not show, and a sequence it ends inside starts no decode; one that opens inside the Bus
Reset's LC:10 with at least 150 µs of it left is a Cold Start with its PHY.

## Opening a capture

**File ▸ Open Capture…** (⌘O) picks the file — one capture, or **both** channel files of a
`.bin` or `.wfm` pair, selected together — and then shows one page, before anything is
decoded:

- **Source** — what the file is: its format, channels and sample rate, its **length**, and
  roughly how much memory loading it all takes for the Links listed (each is loaded and
  kept, so two Links cost twice one), marked *fits* or *does not fit*. The figure is the one
  the loader checks before it reads, so what the dialog calls fitting is admitted. For every
  format but `.sal` the line also says the file is read whole (only a `.sal` reads a window
  without the rest). A `.bin` pair whose timestamps do not give its sample rate away asks
  for the rate here. A digital `.csv` is read at the rate its timestamps give, every row
  weighed at the precision its Time column is printed to. One whose timestamps give no rate
  (fewer than two distinct times, or two times of a channel closer than the 1 PHz limit
  allows) is refused, naming this dialog, which then asks for the rate: the capture opens at
  the rate typed. When the times allow several rates, the rate is guessed: the line above
  marks it *(a guess)*, the rate box offers *read from the times*, and the import warning
  names the rates the times allow, the standard ones first (an analyzer's rates, among
  them 1 GHz, 480 MHz and 48 MHz, and the bus clock rates such as 12.288 MHz, and the rates
  a standard rate is a whole multiple of), then the rounder ones, the higher first: every standard rate and up to eight more, counting the
  rest. The guess also states the rates the shortest level of the times allows, from the
  rate whose sample is as long as that level up; the rate guessed is one of them, and a rate
  named that the level rules out is still named. A rate read from the times is the coarsest grid they all sit on, and times that
  fall only on every few samples sit on the grid of any whole multiple of it as well, so the
  import warning says that the rate may be any whole multiple of the rate read, also when it
  moves a few times to that grid; when the rate read moves more times than another rate the
  times allow, the warning names that rate with the times it moves. When the times sit on
  the grid read and on that of a whole fraction of it all but a few, no more than strays off
  one time in a hundred (one of the times, when there are fewer than a hundred) plausibly
  leave, the warning names that coarser rate with the times
  its grid moves: a stray half a sample off and an edge on an odd sample of twice the rate
  are the same timestamps. Three hundred times or more at random gaps, about half of them
  off the coarser grid, name none; ten or so can name it, as so few times do not show its
  few moves to be more than strays. Timestamps printed so coarsely that other
  rates hold them too, such as times printed to the ns, are weighed against every rate of
  two significant digits that holds them from an eighth of the finest rate the print places
  a time at up to that rate (125 MHz to 1 GHz for times printed to the ns), and when nothing decides between them the rate is
  a guess naming them. A grid that holds every time inside its printed interval, never at its end, is weighed as holding them so. When the rate read has more than three significant digits and no standard rate is a whole multiple of it, as a forwarded clock's few gap values can give, every standard rate that holds every time is named first, whatever the times decide. Type the rate here if it is another. Whenever a warning about the rate read sends you here, the
  dialog offers the rate box, set to *read from the times*. The box takes any whole number of hertz up to the readers'
  1 PHz limit and refuses a digit past it; its tooltip names the limit. A typed rate reads every time at its nearest sample, and the
  warning counts the times off its grid. *Export Capture…* writes a CSV's times with three
  decimals past the sample period, so the export reopens at its own rate, or, when every
  edge falls on every few samples, at the coarsest grid the edges hold. A digital CSV's first
  row gives the levels at the capture's start and changes none: when the rate read with it is
  a guess and the other rows give a reading that is not, the rate is read from the other rows,
  so an export with an idle lead-in before its first edge reopens at its rate too.
- **Links** — one row per Link: its **name** (*Link 1*, *Link 2*… by default), its
  **clock** and its **data** channel. A digital channel is listed with its edge count,
  rounded (~9.8M, ~163k); a smaller count marked `~` is an estimate (always for a `.sal`;
  for a `.csv` or `.vcd` past its first two million rows or edges). An analog channel has no
  edges until it is thresholded, so no count. The busiest channel
  is offered as the clock and a quieter one as its data (a forwarded clock toggles every
  UI). **+ Add a Link from this file** adds a row from the channels left over; **–**
  removes one. An analog capture (`.wfm`, a scope `.csv`) also has optional Schmitt
  thresholds, hi and lo, per line; blank detects them from the trace.
- **Decode** — **All of it**, or **From … to …** (in s, ms or µs, by the capture's length),
  with the window's length and
  memory beside it as you type. When all of a `.sal` would not fit, the page opens on the
  largest window predicted to fit.
- **Into** — with Links already open: **Replace the open Links**, or **Add to them**, with
  a **Time Offset** (ms) placing this file's time zero on theirs.

Open stays greyed out, with the reason shown, until every Link has its own name and two
channels of its own and the window ends after it starts.

## Multiple Links

A SWI3S **Link** is one Manager and its Peripherals on one bus (spec §4.7). A system can run
several Links side by side, and Analysis mode can show them together: open the first
capture as usual, then add each further Link.

**Adding a Link.**
- **File ▸ Open Capture…** with **Add to them** chosen opens another capture, of any
  format, as further Links, named in the dialog.
- A file with spare channels can give several Links at once: **+ Add a Link from this
  file** in the dialog. Links from one file share its timeline, so they are aligned from the
  start.
- Links from separate files each start at their own time zero. Place one with the dialog's
  **Time Offset**, or later (below).
- Links may differ in PHY, column count and row rate.
- To try it without a capture: **File ▸ Open Demo Capture ▸ PHY2**. It opens
  the PHY2 demo as Link 1 and the flow-control demo as Link 2, as one analyzer would record
  both buses, with Link 2 starting about 2.47 ms later.

**Which Link a pane shows.** Four pane groups each show a Link of their own, chosen by the
picker in the group:
- **Commands**: the picker in its header, which also offers **All Links**.
- **Registers and Statistics**: the picker in their title bar.
- **Bus Grid**: the picker in its title bar.
- **Capture, CDS, Audio, Samples and Timing**: the picker in their title bar, which also
  offers **All Links** (below).

So Registers can show one Link while the Bus Grid shows another. **View ▸ Links ▸ Link 1,
Link 2, …** (⌘⌥1…9) shows a Link in every group at once. All the groups follow the one
playhead: each shows the same instant on its own Link.

**The active Link** is the one the menus act on, and it is drawn bold on the Timeline. It is
the Link of the pane you last clicked or tabbed into; coming back to the window from another
one, or closing a menu, leaves it as it is. A menu that belongs to a pane always acts on that
pane's Link:
- **Audio**, the capture items of **File** (Export Capture, Locate Sub-Capture), and
  Decode's Dataport Scramblers and Manual SSP: the signal panes' Link.
- The grid items (**File ▸ Export Visualizer CSV / Export Bus Grid Image / View Bus Grid in
  Visualizer**, **Decode ▸ Force Column Count**) and the grid's own toolbar: the Bus Grid's
  Link. **Decode ▸ Import Visualizer CSV** asks which Link the config is for (the Bus Grid's
  first); the update is imposed on it and the compare made against it, and the Bus Grid and
  Registers then show it.
- **Devices** (Device Names, Register Maps, Hub Depths) and Compare: the Registers group's Link.
  Each Link has its own 12 devices, so these dialogs, and Dataport Scramblers, name the Link
  in their title, and an **On Bus** ✓ marks each device that answers that Link's Pings.
- **Commands** export and commit jumps: the Commands pane's Link.

With several Links open, the dialogs, prompts and status messages of these items name the
Link they act on.

**All Links** in the Commands pane (the picker's last entry, or **View ▸ Links ▸ Commands:
All Links**, ⌘⌥0) lists every Link's commands in time order, with a **Link** column. Time
is shared time, with each Link's offset applied. Filters apply across all Links: a device in
**Filter ▸ Devices (every Link)** is that device on every Link, and each Link's timeline
band draws, and its ← / → step through, the commands the filter leaves. With one Link in
Commands, the bands of the other Links draw every command. Selecting a
row shows that command's Link in every pane. **Commands ▸ Export as CSV** from All Links
writes every Link's commands in time order, with a Link column and each command's shared
start time. **Next / Previous SSCR/DSCR Commit** from All Links steps through every Link's
commits in shared time, making each commit's Link the active one.

**All Links in Capture, CDS, Audio, Samples and Timing** (their picker's last entry, or
**View ▸ Links ▸ Signal Panes: All Links**, ⌘⌥⇧0) shows every
Link at once:
- **Capture, Audio, CDS, Samples and Timing** stack one pane per Link, each named, all at
  the playhead's instant on their own Link. Their time axes and Time columns read shared time
  (each Link's offset applied); the Capture and Audio panes cover the whole span of every
  Link, and zooming or panning one moves the others with it, ticks at the same times.
  Clicking, dragging a cursor, picking a row or a Timing pane's **View Worst UI** in a
  Link's pane acts on that Link, and makes it the active one. One Audio pane plays at a
  time. Each Timing pane keeps its own region, filter and edge-flavour colours.
- The **Bus Grid** stays one Link at a time: it has its own picker.

Picking a Link in the picker (or View ▸ Links ▸ Link n) goes back to one Link, and the
panes go back to their one-Link height.

**The Timeline** stacks one band per Link on a shared time scale. Zooming or panning any
band moves them all. With two or more Links each band is labelled with its Link: click the
label to show that Link everywhere, or double-click it to rename the Link. Drag the dock's edge to make the
bands taller or shorter.

**Cursors** belong to the Link they were placed on, and are drawn only on that Link: on
its Timeline band, and in Audio and Capture when they show it. Clicking a band makes that
Link the active one, so **⌘B** places the next cursor on the band you clicked.
Next / Previous Cursor step through the active Link's cursors.

A pair can span two Links, which is how an event on one bus is timed against another:
click Link 1's band at the first event and press ⌘B (A1), then click Link 2's band at
the second and press ⌘B (A2). The **Cursors** pane has a **Link** column naming each
cursor's Link ("Link 1 → Link 2" for a pair across two). The pair always shows the time
between them. It shows rows only when both Links run the same row rate for the whole time
between the two cursors, and UIs only when they run the same UI rate for that time, so
where either rate changes on either Link in between, that count is not shown. Each Link must also have
been recording for that whole time. On one Link, rows and UIs are counted, so they are
always shown. Clicking a row shows its cursor on its own Link.

**Time offsets.** Each Link's time offset places its capture on the shared time.
- When adding, the Open Capture dialog's **Time Offset** places the new Links.
- **Set Time Offset…** on a Link's timeline label (right-click) enters it in µs, ns, ms, s
  or ps, from −1000 s to 1000 s. Positive means that Link's capture started later. OK with no
  number typed keeps the offset as it was, also one past ±1000 s that Align set.
- **Cursors ▸ Align Links on Cursor Pair…** sets it from events. Put one cursor on each Link at
  the same physical event (⌘B on one, then on the other) and choose the pair. The
  second Link moves so the two coincide.
- Changing an offset moves only the time mapping. Nothing is re-decoded, and each Link's
  cursors move with it.

Right-click a Link's timeline label for **Rename Link…** (double-click renames too),
**Set Time Offset…**, **Remove Link…** and **Show This Link Everywhere**. A removed Link takes its
cursors with it, after a confirmation. With two or more Links, exports are named for the
Link they come from, for example `commands_Amp_bus.csv`: Links whose names differ only in
case or punctuation get `_2`, `_3`, …, and a long name is shortened so every export's file
name fits, so no two Links' exports share a file. A saved workspace reopens
every Link with its name, offset and pane layout.

## Partial captures & finding the SSP

A **partial capture** starts *after* the bus was configured — the setup
`WriteA32`/commit sequence and the Stream Sync Point (SSPA/SSCR) are not on the wire.
A register such a capture never writes or reads is not taken to hold its reset value, and
the import notes say where the decode had to read one there. A port whose `ScramblerEn` or
`SampleSize` the capture does not hold is decoded at its reset and named, since a wrong
value there changes the audio and nothing else. A port whose channel enable (`EnableCh`) the
capture does not hold, and that it never runs, is not decoded: one note per device lists those
ports, which may be running unseen; import the Visualizer config CSV to decode them. A scrambled port
the capture first sees configured while it runs keeps every sample; the first few, read
while its descrambler settles on the wire's bits, may be wrong, and a note counts them. Its
flow-control handshakes are checked from the first one whose request the capture holds. A
capture that begins with a Cold Start bring-up, or a generated demo, starts from the reset.
A commit whose new column count the capture does not hold is followed at the commit: the
count that frames the most commands after it is taken from its first row, and an import note
says so. A capture that opens with more noise than the column detector's window is framed at
the count the first command-confidence resync detects, and a note says so. After 8192
rows in which no command decodes, a decode that finds no framing under which one does
carries on in the framing it had; when still no command decodes, a note says that framing
is a guess. The same note follows when a later resync or clock resume moves Column 0, or
a later bring-up begins, before a command decodes in that framing. Inside an opening the
leading window's note already covers, no second note is added. A PHY3 decode holds its
column count and runs no resync: there the same note follows when no command begins within
4096 rows of the last one's start, the most the specification lets a Manager go between
Pings. A later bring-up gets the note, once, when no command begins within 4096 rows of
its first row, where a command decoded before it. A port the
decode runs enabled but decodes no sample of is named in an import note. On PHY3, when the
port runs from a commit whose `NumColumns_Next` write the capture does not hold, the note says
the column count from that commit is unknown.
Two things are then missing:

1. **Port geometry** — the decoder can't snoop it. Supply it with **Decode ▸ Import
   Visualizer CSV…** — pick a config CSV and choose **Update** to impose its data-port
   config on the open capture, or **Compare** to overlay it in the Register Map (the current
   Visualizer authoring can be compared, not imposed). Compare shows each register the CSV
   names with its expected value, in the CSV Import colour, in place of the staged value;
   hover the row to see what the register held without the overlay: the value the bus wrote or read back, its reset value when the bus never wrote it, or the value a CSV import or a manual edit set.
   Its box counts the registers that differ from the decoded values **at the playhead**, the
   ones the Registers pane and its tooltips show there; move the playhead and the status bar
   gives the count there. The config drives the decode from row 0,
   so audio reconstructs: it is the register state the capture starts from, in every region
   framed at its column count, and a region of another width runs the ports the wire
   configures. Writes on the wire apply on top of it and later writes win: a write to a
   single-ranked register, or to a dual-ranked register's writable `_CURR`, applies at once,
   and a write to a dual-ranked register's `_NEXT` applies when a commit copies `_NEXT` to
   `_CURR`, so one that is never committed changes nothing. The Manager's own ports, which no register on the bus
   holds, run as the CSV states them. The Bus Grid, the Register Map and **Save Visualizer
   Config** show each region the config its audio decodes from, the Manager's ports aside:
   they show none. The frame
   geometry is the capture's: a bring-up's Safe-Lock count, a committed `NumColumns` and, on
   PHY3, a committed `CDS_HorizontalStart` frame the rows after them, and the commands the
   capture opens with frame its first rows. A commit whose `NumColumns_Next` write the capture
   does not hold commits the CSV's `NumColumns`. The CSV's column count frames the first rows only
   when they hold no command to frame them by; when the capture's commands frame them at
   another count, they decode at that count and a note names both counts (pin the region if
   the CSV's is right). DeviceNumber_REG must be 0-11 for a peripheral port; a port with
   any other device number is ignored, and a port the row does not cover (no row, or a short
   one) is on Device 0. Only the ManagerDataport flag makes a Manager data port. A
   DeviceNumber_REG that is not a whole number, or that names no device (a negative one
   without the ManagerDataport flag included), disables the port and is saved as written by
   Save Settings and in a workspace. A capture with **several config regions** (a cold start's
   Safe-Lock-2 → 8 → 16 columns) takes the CSV into the region under the playhead **only**:
   that region decodes with the CSV's ports and width, and every other region, and every
   command, decodes as the wire says. The region is labelled `8-col (CSV)` in the timeline,
   its registers show as *CSV* in the Register Map, and the import is saved in the
   workspace. The CSV is read when it is imported, and its import warnings shown then. A
   region CSV that cannot be opened is refused, as a global import refuses it; one a
   reopened workspace cannot read stays listed on its region, decoding nothing, until you
   remove or replace it.
   **Decode ▸ Remove … from This Region** takes it out again (the item names the
   CSV, and is enabled only while the playhead's region has one). Use the **TX map** (Bus Grid ▸ Show Toggles) to see which
   columns actually carry data and confirm the config matches the wire.

   If the grid still shows the wrong number of columns — the wire never carried a
   `NumColumns` commit to snoop, or the blind column detector mis-locked — pin the width
   with **Decode ▸ Force Column Count…**. It applies to the config region under
   the playhead **only**, so a capture that genuinely changes geometry mid-stream keeps
   decoding its other regions as the wire says. A pinned region is labelled
   `16-col (forced)` and outlined in the timeline, so a forced width never looks like a
   snooped one. Enter `0` to remove the pin. Pins are saved in the workspace. With a
   Visualizer CSV imported, the prompt names and offers the column count that CSV decodes
   at: its `NumColumns_REG` + 1, clamped to the decoder's column range as the decode clamps
   it; a CSV that no longer reads, or whose `NumColumns_REG` is not a number, offers none.

2. **The SSP** — a data port with **interval > 1** transports on 1 of N rows; the SSP
   marks which (`row_in_interval == 0`). Without it, the port decodes at an arbitrary
   phase — only 1/N rows land right and the audio is garbled. An import note says where a
   config CSV's ports start running with no SSP in the capture to phase them.

   **If the capture contains an SSPA this is handled for you.** An SSPA announces a
   Stream Sync Point without committing anything, so it pins the phase; Studio adopts the
   first one automatically and applies it **backwards as well as forwards**, so the rows
   *before* the SSPA decode correctly too (the decoder on its own only re-anchors from the
   row it reaches). Nothing to configure — it applies when a config CSV supplies the ports
   of the first region and no setup commit is on the wire before the Link first stops (a commit after a
   later bring-up phases that Link's ports only). Every re-decode derives it again, so it
   follows a config CSV imported, removed or edited later. Setting an SSP row by hand
   overrides it; clearing that row returns to it.

   With no SSPA, pick the phase by ear:

   - **Decode ▸ Manual SSP Move ▸ Set SSP at Playhead Row**, then **Move SSP +1 / −1 Row**
     (⌘L / ⌘K) to step the phase until the audio is clean. The phase repeats
     every interval, so stepping by 1 cycles all N.
   - **Clear Manual SSP** returns to the default anchor: the SSPA's where the capture has
     one, else the decode start, as a reopened workspace has it.
   - An SSP row is a whole number from 0 to 2^63 − 1; one outside is refused when it is
     set.
   - Manual SSP only re-phases audio when a config CSV supplies the ports of the first
     region (it needs the port geometry); on a capture with no decodable audio it changes
     nothing.

A **PHY3 (DLV)** partial capture decodes from the first row it holds, wherever the capture
starts in a row: the recovered clock locks once 64 consecutive rows open on their Row Sync
edge, and works back from there over the rows before. Only a sample in flight at the start, and a scrambled channel's first
samples (named in an import warning), are left out. Its column count is the one whose decode
reads the most CRC-valid commands; of two counts that read as many, the one whose first command
comes earlier is taken, which on a row-periodic data line can be the wrong count and phase. A
column count the caller forces is kept as given. Unless a pin or a CSV sets it, or the decode follows a
NumColumns commit in the capture, an import note says the count is a guess, however many
commands decode at it. A pair whose channels are swapped is read the other way round, with or
without a bring-up, and an import note says so. A port decoded at fewer than 3 capture samples
per UI gets an import note giving the samples per UI it was decoded at: its data columns may be
mis-sampled at that rate, so capture at a higher rate.

The applied CSV and the chosen SSP row are saved in the workspace and restored on reopen.
Each re-decode reads an imposed CSV, global or on one region, again: a file edited since it
was imported is decoded as it now is, and one that can no longer be read is decoded as it was
read at import, each with one warning naming the file; an older-format CSV is decoded as
upgraded at import, with one warning when the file changes. A warning is given whenever the
file differs from what the previous re-decode found, also when it goes back to an earlier
text, and none while it stays the same.

## Large captures

A `.sal` is a ZIP of delta-coded transitions, so it expands enormously on open: the inflated
payload is several times the file, and the edge arrays it decodes to several times that.
Before opening anything, Studio predicts the whole-file peak memory from the ZIP directory
alone — no inflating, no decoding — and the Open Capture dialog shows it against the
budget; when all of it would not fit, the dialog opens on a **time window** that does. The
capture's length and each window's figure come from each channel's block headers, which
the dialog reads by inflating each channel once without decoding or keeping it, so on a
large capture it takes about as long to appear as the file takes to read.

- **The prediction is for a whole-file decode as it is now**: the inflated payload plus
  twice the edge arrays (the result, and one block's worth of deltas while it is built). A load
  predicted to fit the budget below is attempted.
- **The budget is 60% of free memory.** A load predicted past it is not attempted, and the
  dialog opens on a window that fits. A load that fits but is predicted past 8.6 GB (8 GiB)
  is labelled *large, so opening may be slow* and is yours to open whole or not.
- **Every format is checked against the same budget.** A digital or scope CSV, a `.wfm`
  pair and a `.bin` pair are refused before they are read when their predicted peak would
  not fit; a VCD,
  which has no index, stops loading as soon as its edges pass the budget. These formats are
  read whole whatever the window, so the remedy is a shorter export or more free memory.
- **The decode after the load is watched, not predicted.** How much audio a capture
  decodes to depends on its bus config (from a few hundredths of a sample per UI to nearly
  one for 1-bit PDM), so it cannot be known before decoding. While it runs, free memory is
  read every quarter second; if it falls below a floor (10% of RAM, at least 1 GiB) the
  decode is stopped and says so, before macOS starts compressing memory, and you can open
  a window instead. A re-decode stopped this way keeps the decode you had.
- **A large capture's audio is kept in files of a temporary folder.** When the folder is
  full or refuses a file, at the open or later (the first draw, a Filter & Gain apply, an
  export or a playback that resamples), the audio moves to memory, and an Import warnings
  window names the capture and the reason when the move happens.
- **You can ask for a window on purpose**, in any format, with the dialog's **From … to
  …**, even for a capture that would fit. For a `.sal` only the overlapping blocks are
  decoded, streamed straight out of the ZIP; other formats are read whole and cut. Either
  way the result is rebased so the window starts at time 0, and a saved workspace reopens
  the same window. Handy when you already know you want 20 s out of 176.
- **For a `.sal`, a window's memory is the window's, not the file's**, including near the
  end of a long capture, and however large Logic 2 made its blocks. A window is priced by
  the blocks it overlaps, at most one edge per byte of their data and one per sample, not by
  its share of the capture's length, so a window over the busy end of a capture that idles
  for most of its length is priced at what it holds. Reading runs through the whole file:
  every block before, inside and after the window is decoded and checked the same way as in
  a whole read, a chunk at a time, so a window's open takes about as long as the file is
  big. A block before or after the window that does not decode is an import warning naming
  its channel and where it starts; the window itself is read. Whole or by window, a block
  level that contradicts the transitions before it, a channel with more or fewer blocks than
  its header states, and two channels that end at different samples are import warnings. So is a file whose channel cannot be read past the window (its
  compressed data or its checksum is damaged): the warning names the channel and the sample
  it can be read to. A window that runs past that sample is refused, and the message names
  the sample a window must end by.
  A version-3 channel whose block chain does not account for all of its data (a cut or
  zero-filled tail, a damaged header) is refused, whole or by window. A channel is
  searched for its chain at most four times: each search reads the channel from its start
  and follows the next possible chain start in order (readings of one header a byte apart
  count as one), so a channel with four or more possible starts ahead of its chain is
  refused. The message names the channel and why: how many possible chains it tried, from
  which byte offsets, and the byte offset where the longest of the possible chains it tried
  breaks; where no chain starts anywhere in the channel's data, that none was found; and,
  with possible starts left, that the search stopped after its four passes. Open Capture
  lists the same message among the file's notes before anything is loaded.
- If Studio cannot offer a window (a file with no block index) it says so rather than
  attempting the load; export a shorter range from Logic 2 instead.

Two things help independently of memory: close the panes you are not reading (a hidden pane
does no work on a playhead move), and keep Capture's *Show Samples* overlay off when zoomed
far out.

## Menus

**Mode** comes first, and every other menu shows only what applies to the mode: the Bus
Visualizer and Timing Calculator have Mode, File, View and Help; the Bus Analyzer adds
Commands, Decode, Devices, Audio and Cursors. There is no Links menu: a Link is named and
added in **Open Capture**, its own actions are on its timeline label's right-click, and
showing Links is **View ▸ Links**. **⌘O / ⌘S** (Ctrl on Windows and
Linux) open and save the current mode's file. Items that act on a capture are greyed out
until one is open, submenus included (Commands ▸ Filter, Decode ▸ Manual SSP Move, the
playback device and bit depth, and Audio's per-stream submenus, which also need audio);
opening files, the View menu and Help are always available; **Waveform Colors and Line
Weight…** and **Preferences…** are offered in the Bus Analyzer only, with or without a
capture. The Capture, CDS, Audio, Samples and Timing panes are the **signal
panes**: one pane group, with its own Link picker.

- **Mode** — *Bus Visualizer* (⌘1), *Timing Calculator* (⌘2), *Bus Analyzer* (⌘3).
- **File**, Bus Analyzer — *Open Capture…* (⌘O: a Logic 2 `.sal`, a digital `.csv`, a
  `.vcd`, a Tektronix analog `.csv`, or **both** channel files of a `.bin` or `.wfm` pair,
  multi-selected — see **Opening a capture**); *Open Demo Capture ▸ PHY1, PHY2, PHY2 (Flow
  Control) or PHY3 (DLV)* (see **Demo captures** below); *Open / Save Workspace…*
  (⌘S, a `.swi3s` file; older `.json` workspaces still open; see **What a workspace keeps**
  below); *Export Capture…* (one dialog — pick the format `.sal` / `.bin` / CSV, which signals + their names, the range (whole capture or a
  time / bus-row / UI window), and the output file; in the Bus rows and UI ranges, To is the
  last row (or UI) included, and From and To may be equal to export one row; a Time range runs
  from From up to To, and a To at the end of the capture keeps the last edge; a name typed with
  no folder, or a relative one, is written in the folder the dialog started in (the last one
  used, else your home folder), `~` is your home folder, and typing `.sal`, `.bin` or `.csv`, in
  any case, chooses that format); *Locate Sub-Capture…*; *Export
  Visualizer CSV…*, *Export Bus Grid Image…* (SVG/PNG; a name typed without an extension takes
  the chosen format's; a grid whose PNG raster would exceed 1 GiB (about 268 million pixels) is
  refused, so export a very large grid as SVG or draw fewer rows) and *View Bus Grid in Visualizer*,
  which opens the grid's config as of the playhead in the Bus Visualizer. A data port you
  named (Audio ▸ right-click a channel ▸ **Rename…**) keeps its name there: its chip reads
  `AMP1`, the maximized grid's key reads `AMP1`, and **Save Settings (CSV)** writes it to
  the Name row like a name typed in the chip. A port with no name keeps the Visualizer's
  default, `DP2`. *Export Visualizer CSV…* writes the same names in its Name row.
  Every Save and Export dialog (workspace, bus config CSV, bus model JSON, timing settings JSON,
  commands CSV, Visualizer settings CSV, Export Capture Browse) adds the format's suffix to a
  name typed without it; an extension that is not the format's (a dot inside a name such as
  `run 1.5`) does not count as one. The grid image keeps `.svg` or `.png` as typed, and a
  workspace keeps `.json`. A suffix the app adds to a name that names an existing file asks
  'Replace it?'; Export Capture asks when OK is clicked, naming every file it would replace.
  Export Capture creates a folder of the output path that does not exist, for every format.
- **File**, Bus Visualizer — *Open / Save Visualizer CSV…* (⌘O / ⌘S, the authoring CSV);
  *Export Grid Image…*; *Export Bus Model (JSON)…* (the placed bus model).
- **File**, Timing Calculator — *Open / Save Timing Settings…* (⌘O / ⌘S, the calculator's
  inputs as JSON, incl. the selected PHY; a value a file leaves out takes the selected pair's
  default, and the Specification column always shows the pair's tables); *Export Results…* (the inequalities and results,
  as CSV, as the page's button does); *Copy Summary* (⌘C, the summary as plain text);
  *Export Diagram…* and, in the dark appearance,
  *Export Diagram on Light Background…* (the term diagram, or an inequality drawn whole, as
  PNG, SVG or PDF).
- **File** ends with *Quit* (⌘Q) in every mode. Ctrl+C in the terminal that launched the
  app quits it the same way; if that quit hangs, a second Ctrl+C ends the process at once.
- **Commands** — *Filter* (expression search; multi-select Commands / Devices / Groups,
  with Commands' quick picks All ⌘4, None ⌘5, All excl. Ping ⌘6, Commit ⌘7; Errors Only);
  *Next / Previous SSCR/DSCR Commit* (⌘> / ⌘<); *Export as CSV…*.
- **Decode** — everything that changes what the capture decodes to, so each re-decodes:
  *Import Visualizer CSV…* (impose a config CSV on the capture from row 0, or on the
  region under the playhead when the capture has several, or compare it,
  or the authored config, in the Register Map — clear the comparison with the **Clear
  Compare** button there); *Remove … from This Region* (drop the playhead region's CSV);
  *Force Column Count…* (pin the bus column count for the config
  region under the playhead); *Dataport Scramblers…* (Auto / On / Off per device and data
  port); **Manual SSP Move** (see above).
- **Devices** — *Device Names…*; *Register Maps…* (import peripheral vendor maps); *Hub
  Depths…*.
- **Audio** — *Playback Output Device / Bit Depth / Decimation*; *Filter & Gain* (a
  stream's DC blocker, high-pass and gain); *Export…* (WAV).
- **Cursors** — *Toggle Cursor at Playhead / Next Cursor / Previous Cursor / Clear Cursors*
  (⌘B / ⌘] / ⌘[); *Align Links on Cursor Pair…* (two or more Links).
- **View** — in the Bus Analyzer, show/raise any pane (Timeline, Registers, Statistics,
  Cursors, Bus Grid, Capture, CDS, Audio, Samples, Timing); *Maximize Pane* / *Restore
  Panes* (⌘⇧M: the selected pane alone in the window, and back; see **Analysis panes**; in
  the Timing Calculator, the Timing Inequalities given the whole page; in the Bus Visualizer,
  the grid);
  **Links** (two or more Links:
  *Commands: All Links* ⌘⌥0, *Signal Panes: All Links* ⌘⌥⇧0, and one
  entry per Link, ⌘⌥1…9, to show it in every pane); **Appearance** (Follow System /
  Light / Dark); *Waveform Colors and Line Weight…* (Ctrl+, on Windows and Linux; on macOS also
  **Preferences…**, which macOS shows in the application menu as Settings…, ⌘,): the line
  colours, per theme, for data ports, cursor pairs, the Capture DP/DN traces and the
  Timing edge flavours, and the Audio and Capture line weights (1–4 px). A colour below 3:1 contrast on that theme's plot is marked
  ⚠ and still allowed; *Reset to Defaults*, on those tabs, restores all of them.
  In the Timing Calculator, *Diagram Colors, Lines and Fonts…* opens Preferences on its
  **Timing Diagrams** tab, for the term diagram and the whole-inequality view: a colour per
  theme for each kind of line (the clock waveform, the data waveform of each driving device
  (the Manager, a Peripheral or Peripheral A, Peripheral B), the V_DD and GND rails, a
  receiver's offset GND, the 20 % and 80 % levels, the thresholds, the guides, the span,
  interval and flight arrows, the margin as a gap and as
  short, the release tick, the keeper's response and the time axis) and for the titles and the
  dim notes; each line's weight and, for the levels, rails and guides, its
  style (solid, dashed, dotted or dash-dot), and a
  driver's high-Z style; the arrowheads, the dots' radius, the release tick's and the axis
  ticks' length; and the family, size and weight of the title,
  the panel headings, the row names, the span labels, the level labels, the axis numbers and
  the notes, and the size of labels in a narrow column. Weights and sizes are in px. The open
  diagram redraws as each value changes; **OK** keeps the settings and **Cancel** puts the
  previous ones back. *Reset to Defaults*, on this tab, restores its settings alone. **Export
  Settings…** writes every setting, defaults included, to a JSON file, and **Import
  Settings…** reads one back; an entry it cannot read is listed in an Import warnings window
  and the rest are read, and a file that is not a settings file is refused with a message.
  Exported diagrams use the same settings. A colour below 3:1 on that theme's diagram
  background is marked ⚠ and still allowed.
- **Help** — *SWI3S Studio User Guide* (this guide); *Keyboard Shortcuts…* (including
  **Playhead navigation**); *Timeline Marks Legend…* (Bus Analyzer: what each Timeline mark means, the **Playhead** and
  **Cursor** among them); *About SWI3S Studio* (on macOS, in the
  application menu).

**Demo captures.** Each **File ▸ Open Demo Capture** entry decodes a synthetic capture and
opens it with the workspace bundled with it (`data/demos/phy1.swi3s`, `phy2.swi3s`,
`phy2_flow_control.swi3s`, `phy3.swi3s`): named data ports (for example `AMP1`, `AMP2`,
`MIC1` / `MIC2` or `MIC`) and config regions, the Audio pane's channels and zoom, the Commands
filters, the Capture pane's view, the Registers pane's opened blocks and filters, and the
dock layout.
- **PHY1** — a slow 4-column PHY1 bus whose ports are repositioned mid-capture.
- **PHY2** — two Links: a PHY2 bus stepping 2 → 8 → 16 columns as Link 1, and the PHY2 (Flow
  Control) demo as Link 2, starting about 2.47 ms later on the shared timeline (see
  **Multiple Links**).
- **PHY2 (Flow Control)** — a PHY2 bus whose data ports are named for their flow control:
  `No Flow Control`, `TX Synchronous`, `RX Synchronous`, `Asynchronous`.
- **PHY3 (DLV)** — the differential DLV bus, its bit clock recovered.

**Imports at a glance.** Digital sources (`.sal`, digital `.csv`, `.vcd`, `.bin`) and
analog scope sources (`.wfm`, analog `.csv`) all open through *Open Capture*. Analog
volts are thresholded to logic with an automatic mid-rail + 10% hysteresis (or the
dialog's thresholds), and — with exactly two channels, left as offered — the forwarded
clock is assigned by transition count. Channels are paired into Links in the Open Capture
page (see **Opening a capture**). Digital-vs-analog `.csv` is decided by the data values (channels that are strictly 0/1 read as digital). A digital `.csv` starts with a header row (a file whose first row starts with a number is refused), and a bracketed unit in its Time header (`Time [ms]`, `[us]`, `[ns]`, `[ps]`) is honoured; seconds are the default. A `.vcd` whose time goes back is refused, the error naming the line and the two times. The open
dialog reopens in the last-used folder, tracked separately per mode (the Visualizer
defaults to `./visualizer_examples`); a large capture shows an n/N decode-progress bar. Closing the window while a capture is decoding, or opening a different capture, cancels the decode in progress; the status bar and the decode dialog read "Closing: cancelling the decode…" until it has stopped (within a fraction of a second). A re-decode of the open capture is not cancelled by opening another capture; it finishes first.

### Import warnings

When an import goes ahead but part of the file was not read as written (rows skipped, times
sorted, a rate assumed, a value masked to its register field, a setting that no longer
applies), an **Import warnings** window opens, titled with the file, listing each warning,
and the status bar gives the count. Each import has its own window; it is not modal, so the
app stays usable while it is open, and its lines can be selected and copied (⌘C). Captures,
Visualizer config CSVs, register maps, workspaces and timing settings all report this way. A
reopened workspace lists its own warnings in one window, and each of its captures in its
own. A file that cannot be read at all is still reported as an error.

A workspace records how each capture's sample rate was decided. When it reopens, a rate read
from the files is read from them again, with the same rate warnings the capture opened with;
when the files now give another rate, that rate is used, with a warning naming both, and a
window keeps its sample numbers at the new rate. A warning on the window as it was given (a
bound that is not a whole sample, a start before the capture, an end past any sample count) is
not repeated, as the workspace keeps the window as it was read. A rate typed in Open Capture
is kept; a rate read from the times, a `.bin` pair's as a CSV's, is read from the files
again. A workspace saved by an earlier version keeps the rate it was saved with, except for a
VCD or analog CSV capture: its rate is read from its file again, whatever the workspace
says.

A `.sal` declares its sample rate in meta.json and in the header of each channel Logic 2
wrote. When the headers agree on a rate meta.json does not give, the `.sal` opens at the
headers' rate with a warning naming both; when meta.json gives none, at the headers' rate with
a note; when the headers disagree with each other, at meta.json's rate with a warning naming
each channel's. A header rate that is not a whole number of hertz is named and not used. A
rate typed in Open Capture replaces them all, with no warning. When the headers disagree and
meta.json gives no rate (and no version-0 channel's times decide), Open Capture asks for the
rate, and opened with none the `.sal` is refused, naming each header's rate. With no rate in
meta.json or in any header, the `.sal` is refused.

A `.bin` file or a version-0 `.sal` channel whose header contradicts itself is reported: an
initial state other than 0 or 1 (the channel starts at its bit 0), an end time that is not a
number or lies before the begin time (it is not used as the capture's end), and transition
times before the begin time or past the end time, which are kept, the capture starting at
the earliest. A `.bin` pair, or two version-0 channels of a `.sal`, whose two end times
differ is reported naming both, on opening and in Open Capture, whose duration runs from the
begin time to the last transition, as the load does. A `.wfm` whose curve would start inside its header is refused. A `.wfm` with a
negative vertical scale is not inverted: levels follow the waveform's own swing, so a line
between −4 V and −3 V reads −3 V as high.

A Visualizer config CSV that starts with a UTF-8, UTF-16 or UTF-32 byte-order mark is read in
that encoding; one that is not UTF-8 text is read as Windows-1252 (or, where that does not fit,
Latin-1) and the Import warnings say so; one larger than 8 MiB is refused. Bus Config, the
decode, the expected registers and the column count all read the text read then, and
Decode ▸ Import Visualizer CSV and File ▸ Open Capture tell a config from a capture by that text.

A config CSV is read once, by one reader, so Bus Config shows, Save Settings writes and the
decode uses the same values. A field given on more than one row takes its last row whole: a cell that row lacks takes the field's default, not an earlier row's value. A number or flag cell is trimmed of white space; a text cell (a Name, the Description) reads as written, so the white space a name holds is kept. A missing or blank cell takes
the field's default — the Visualizer's for an interface or CDS field (so a file without
NumColumns_REG has 16 columns), the register's reset for a data-port field (so a file without
ScramblerEn_REG is scrambled) — and is listed. A value outside its field is read as its register
would hold it (its low bits) for a register field, held in the range the Visualizer allows for
NumColumns_REG, SkippingDenominator_REG, S0Width, S1TailWidth_REG, CDS_BitWidth_REG and
RowsToDraw, and read as the column's number for a DataPortNumber outside 0..31; each is listed.
A cell that is not a value reads as the field's default and is listed.
Save Settings writes every value as it is, a row rate to every digit and a row rate of 0
included. The files bound for the Visualizer (the authored grid, Export Bus Model, Export Bus
Grid as Visualizer settings) write, for a value the Visualizer does not accept (a row rate,
NumColumns_REG, SkippingDenominator_REG, S0Width, S1TailWidth_REG or CDS_BitWidth_REG outside its
range), the nearest value it accepts, and for a row rate of 0 (no rate) the Visualizer's
default, 3072 kHz, and say so.

A workspace's Visualization config is read by the same reader: each saved value is put in its
config-CSV cell, so a saved value and the same text in a config CSV read alike and are listed in
the same words. A saved number past the range of a float (an integer larger in magnitude than the largest
float, about 1.8 × 10^308) is outside every whole-number field, a saved number with no fraction (`2.0`) is that whole
number, and a saved text is read as a cell holding it. A name that is not text reads as no
name and is listed. A port named `DP<slot>` or `DP<number>` reads as unnamed, as from a
config CSV.

A vendor register map (XML) is recognised by its structure, so a namespace, attributes on its
tags or white space inside them do not stop it importing. The map imported is the one a
reopened workspace reads; labels of a field that crosses a byte, label values outside the
field, repeated label values and a map with no registers or no fields are listed.

### What a workspace keeps

A setting you change while a workspace opens, once its first Link appears, is kept, and the
Import warnings window lists it; the window's own layout changes count only after you resize
the window or drag a divider or column.

A saved workspace reopens the window as it was when it was saved:

- **Each Link:** its capture and everything that changes how it decodes (register pins,
  hub depths, scramblers, device names and register maps), its name and offset, its
  Commands filter and column widths, its Audio pane's checked channels, channel-list width,
  zoom, Vertical Zoom, playback decimation and which channels are spectrograms (and their
  frames), its
  Capture pane's zoom and RSP marker, Samples and legend toggles, its streams' colours and
  Filter & Gain, and its data-port and region names.
- **The window:** the cursors, the playhead, the mode, which Link each pane group shows and the
  All Links choices, which panes are open, how they are docked and tabbed and which tab is
  in front, their sizes, the window's size and position, the timeline's zoom, the Commands
  sort and hidden columns, the Samples filters, the Registers device, opened blocks,
  provenance filter and column widths, the Statistics sections folded, and the Timing pane's region, driver
  filter and hidden edge kinds; and the Bus Visualizer and Timing Calculator inputs.

A workspace is saved as UTF-8 text, each character as itself. One larger than Open Workspace
reads (64 MiB of text; register maps are the large part) or with more than 64 Links is not
saved: the message says which limit and, for the size, the part that takes the most of the
file, and a workspace file already there is left as it was.
Save Workspace while a workspace is still opening asks you to wait until it has opened.

Each capture file is recorded relative to the workspace file, so a folder holding both can
be moved or shared, and where it was when saved, in case the workspace moves alone. If a
capture is in neither place, you are asked, naming the path beside the workspace, to
**Locate…** it (any other missing file that was in the same folder, or in a folder beside it
that moved with it, is taken from the same place under the folder you pick; a file of the same
name elsewhere is never taken), to **Skip This Link** and open the rest, or
to **Cancel**. A skipped Link is not opened and is not reported as an error; if every Link is
skipped, nothing opens. A config CSV the workspace names, for the whole capture or for one
region, is asked about the same way, as a config CSV; in the window it is asked before the
Link opens. A Link opened without its config CSV (a file there that does not open, or a source
reopened through `Session.from_source`) decodes as the wire says, with one note naming the file, and keeps naming it: saving the
workspace again keeps the CSV, and a later open that finds the file uses it.

The playback output device and bit depth are not in it: they belong to the computer, not
the capture. A window larger than the screen it reopens on is fitted to that screen. Each
Link also keeps its own Audio and Capture view while another Link is shown, and through a
re-decode. A workspace file that is not writable is not overwritten: the save fails with a
message and the file is left as it was.

## Row / Time reference points

Table Row/Time columns mark the **start** of an entity, so a playhead sample lines the
panes up: a Commands row is the command's opening SPM comma (the row's rising-edge Row Sync
Point); a CDS row is the first of the symbol's 10 bits; a Samples row is the sample's MSB. Bus rows are **0-based** throughout (the first row is
0). The register map reflects the committed state as-of the playhead.

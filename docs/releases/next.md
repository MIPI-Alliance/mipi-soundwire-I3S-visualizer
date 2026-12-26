# SWI3S Studio — next release (in development)

The continuous integration jobs run to the end on the hosted runners. The application is the
same as in 3.4.0, whose changes are in `docs/releases/v3.4.0.md`.

## Testing

- **The Ubuntu jobs install libva2 and libva-drm2.** QtMultimedia's FFmpeg plugin loads both
  libraries, and the check that QtMultimedia resolves every library it loads stops a job whose
  runner image lacks them.
- **The installed-package job gives its own interpreter psutil.** `tools/package_smoke.py`
  runs its children through `tools/proctree.py`, which needs psutil; the job installs psutil
  alone, at the version `requirements.txt` allows, and the package still installs into the
  tool's fresh environment.
- **The platform-scope jobs may run 300 minutes.** The limit exceeds the slowest
  configuration, Windows, with headroom, and stays below the hosted runners' job maximum.
- **The full suite runs in three shards.** `tools/ci_shard.py` splits the test files by name
  into three jobs, each running its files under coverage within 350 minutes, below the hosted
  runners' job maximum; together they run every test once. A coverage job then combines
  their data and fails below 82 %.
- **The Ubuntu jobs install Noto Sans.** The Timing diagrams' layout tests compare each label
  placement with a record per platform, measured with that platform's default font; Noto Sans
  is the Linux record's. A run whose default font is another family skips those tests, and
  one test fails naming both fonts. Each record also holds only on the CPU architecture it
  was measured on; elsewhere the tests that compare with it are skipped, naming both.
- **The Timing diagrams' layout ceilings have ceilings of their own on a shared CI runner**,
  as the other perf budgets do; elsewhere their ceilings are unchanged.
- **Three tests hold on every runner.** The untrusted-JSON case nested past the parser is
  complete JSON, refused as nesting however deep the machine's stack lets the parser read.
  The refused-length check reads its child's own peak memory on Linux, where the child's
  resource usage also keeps the peak of the process it was started from. The native-coverage
  tool names its sources from the checkout's root, so its command line does not grow with
  where the checkout is.

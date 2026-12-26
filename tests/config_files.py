"""A config CSV as the core's path readers take it: `current_file` writes the text every
Studio reader reads (`visualizer_csv.current_text`) to a new UTF-8 file beside the original."""
import os

from swi3s_studio.ingest import visualizer_csv


def current_file(path) -> str:
    """The path of a new file `<path>.cur.csv` holding `visualizer_csv.current_text(path)`,
    whose notes are reported as that function reports them."""
    text = visualizer_csv.current_text(str(path))
    out = f"{os.fspath(path)}.cur.csv"
    with open(out, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    return out

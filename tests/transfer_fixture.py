"""Run the byte-stream handler against test pipes, without a remote shell."""
from pathlib import Path

src = Path(__file__).resolve().parents[1] / "src"
for part in ("transfer_registry.py", "file_transfer.py"):
    exec(compile((src / part).read_bytes(), str(src / part), "exec"))

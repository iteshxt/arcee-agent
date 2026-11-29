"""Arcee: a model-agnostic desktop agent harness for GNOME on Wayland."""

import os
from importlib.metadata import version

# numpy's BLAS runs the wake word model's small matrix products (decision 0021) on one
# thread: with a thread per core it spent five times the CPU (12 ms for each 80 ms
# step against 2.4 ms) for no speed. Set before anything imports numpy.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

__version__ = version("arcee")

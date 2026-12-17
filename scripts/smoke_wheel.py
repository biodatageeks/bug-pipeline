"""Run inside a clean python:3.12-slim-trixie container after `pip install <wheel>`.

Fails when the extension needs a shared library that the image does not have,
or when the engine cannot run a range overlap on two tiny frames.
"""

import glob
import os
import subprocess
import sys

import polars as pl
import polars_bio as pb

package = os.path.dirname(pb.__file__)
extensions = glob.glob(os.path.join(package, "*.so")) + glob.glob(
    os.path.join(package, "**", "*.so"), recursive=True
)
assert extensions, f"no extension module under {package}"
missing = False
for path in sorted(set(extensions)):
    needed = subprocess.run(["ldd", path], capture_output=True, text=True, check=True)
    print(f"shared libraries needed by {path}:\n{needed.stdout}")
    missing = missing or "not found" in needed.stdout
if missing:
    sys.exit("a shared library is missing in this image")

df1 = pl.DataFrame({"chrom": ["chr1", "chr1"], "start": [1, 100], "end": [50, 150]})
df2 = pl.DataFrame({"chrom": ["chr1", "chr2"], "start": [40, 1], "end": [60, 10]})
result = pb.overlap(df1, df2, output_type="polars.DataFrame")
print(result)
assert result.height == 1, result
print("polars_bio", pb.__version__, "ok")

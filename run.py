"""Starts the newest studio_vN.py in this folder (so updates never need config changes)."""
import glob, re, runpy, sys

files = [f for f in glob.glob("studio_v*.py") if re.match(r"studio_v(\d+)\.py$", f)]
if not files:
    sys.exit("No studio_vN.py file found.")
best = max(files, key=lambda f: int(re.match(r"studio_v(\d+)\.py$", f).group(1)))
print("Running", best)
runpy.run_path(best, run_name="__main__")

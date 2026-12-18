import os, sys, tempfile, pathlib
_tmp = tempfile.mkdtemp(prefix="portal-test-")
os.environ["DATA_DIR"] = _tmp
os.environ["BASE_URL"] = "https://podcast.example"
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

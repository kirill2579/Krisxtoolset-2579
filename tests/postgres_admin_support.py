import importlib.util
from pathlib import Path
import yaml
ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('standalone_admin_filters', ROOT/'plugins/filter/postgres_admin.py')
f = importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)
DEFAULTS = yaml.safe_load((ROOT/'roles/postgres_admin/defaults/main.yml').read_text())


import re, pathlib
src = (pathlib.Path(__file__).resolve().parent.parent / "app.py").read_text(encoding="utf-8")
print(re.search(r'APP_VERSION\s*=\s*["\']([^"\']+)', src).group(1))

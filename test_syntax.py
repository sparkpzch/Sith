import ast
files = ['plugins/aunda-parallels/__init__.py', 'plugins/aunda-parallels/wifi_scan.py']
for f in files:
    ast.parse(open(f).read(), f)
    print(f"OK: {f}")
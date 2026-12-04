# PyInstaller spec shared by the Windows and Linux builds.
# Build with: pyinstaller --noconfirm itvr-backups.spec
# Note: PyInstaller cannot cross-compile. Build the .exe on Windows and the Linux binary on Linux.
a = Analysis(
    ["app.py"],
    pathex=["."],
    datas=[("static", "static")],
    hiddenimports=["cheroot.ssl.builtin", "cryptography"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, a.binaries, a.datas, [],
    name="itvr-backups",
    console=True,   # keep a console so the log and reset-password CLI stay visible
    upx=False,
)

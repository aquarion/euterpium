# euterpium.spec — PyInstaller build spec
# Build with:  poetry run pyinstaller euterpium.spec

import sys
from pathlib import Path

block_cipher = None
project_root = Path(SPECPATH)  # noqa: F821  (PyInstaller injects SPECPATH)

a = Analysis(
    ['main.py'],
    pathex=[str(project_root)],
    binaries=[],
    datas=[
        # Bundle the default config and icon as data files
        ('euterpium.ini', '.'),
        # Pinned Swagger UI version + SRI hashes for the /api/ docs page
        ('swagger_ui_assets.json', '.'),
        ('../icons/app_icon.png', 'icons'),
        ('../icons/app_listening.png', 'icons'),
    ],
    hiddenimports=[
        # tkinter and its sub-modules are sometimes missed
        'tkinter',
        'tkinter.ttk',
        'tkinter.messagebox',
        'tkinter.filedialog',
        # Imported lazily (inside functions) so the tray never loads tkinter
        'ui.main_view',
        'ui.settings_window',
        # pywinrt WinRT machinery
        'winrt.windows.media.control',
        'winrt.windows.media',
        'winrt.windows.foundation',
        # win11toast pulls in these at runtime
        'win11toast',
        'winrt',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # Nothing in the app imports these; keeping them out trims the bundle.
        # (unittest/setuptools/pkg_resources are deliberately NOT excluded:
        # third-party packages sometimes import them lazily.)
        'pydoc', 'doctest', 'pytest', '_pytest',
        'matplotlib', 'scipy', 'pandas', 'IPython',
        'PyQt5', 'PyQt6', 'PySide2', 'PySide6',
        # Former REST API dependencies (flask-restx and its transitive deps), now unused
        'flask', 'flask_restx', 'werkzeug', 'jinja2', 'jsonschema',
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)  # noqa: F821

exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='euterpium',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,          # no console window
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='../icons/app_icon.png',  # taskbar / exe icon
)

coll = COLLECT(  # noqa: F821
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='euterpium',
)

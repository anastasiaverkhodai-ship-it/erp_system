"""Build the Finder launcher from a clean release export into a new directory."""
import argparse
import os
from pathlib import Path
import plistlib
import shutil
import subprocess as sp
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def build(destination):
    destination.mkdir(mode=0o700)
    bundle = destination / "Contents"
    resources = bundle / "Resources"
    code = resources / "erp"
    binary = bundle / "MacOS" / "ERP"
    binary.parent.mkdir(parents=True)
    code.mkdir(parents=True)
    for folder in ("app", "scripts", "alembic"):
        source = ROOT / folder
        if any(f.is_symlink() or f.name == ".env" for f in source.rglob("*")):
            raise ValueError("Build from a clean export")
        shutil.copytree(source, code / folder, ignore=shutil.ignore_patterns(
            "__pycache__", "*.pyc", ".DS_Store", "*.m", "*.swift"))
    for name in ("alembic.ini", "requirements-release.txt",
                 "docs/normative_evidence/2026_12_07_completion/psp_catalog/normative_policy_manifest.json"):
        (code / name).parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(ROOT / name, code / name)
    info = dict(CFBundleName="ERP", CFBundleDisplayName="ERP", CFBundlePackageType="APPL",
                CFBundleExecutable="ERP", CFBundleIdentifier="ua.erp.local.firstlaunch",
                CFBundleShortVersionString="1.0", CFBundleVersion="1", CFBundleDevelopmentRegion="uk",
                CFBundleIconFile="ERP.icns", NSHighResolutionCapable=True, LSMinimumSystemVersion="13.0")
    (bundle / "Info.plist").write_bytes(plistlib.dumps(info))
    with tempfile.TemporaryDirectory() as work:
        cache = "-fmodules-cache-path=" + work
        flags = ["/usr/bin/clang", "-fobjc-arc", "-Wall", "-Werror", cache, "-framework", "Cocoa"]
        sp.run([*flags, ROOT / "scripts/first_mac.m", "-o", binary], check=True)
        icons = Path(work) / "ERP.iconset"
        icons.mkdir()
        generator = Path(work) / "mark"
        sp.run([*flags, ROOT / "scripts/first_icon.m", "-o", generator], check=True)
        sp.run([generator, icons], check=True)
        sp.run(["/usr/bin/iconutil", "-c", "icns", icons, "-o", resources / "ERP.icns"], check=True)
    sp.run(["/usr/bin/codesign", "--sign", "-", "--timestamp=none", destination], check=True)
    sp.run(["/usr/bin/codesign", "--verify", "--strict", destination], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    os.umask(0o077)
    build(parser.parse_args().destination.absolute())

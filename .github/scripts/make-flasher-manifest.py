#!/usr/bin/env python3
"""Generate the Raspberry image manifest read by Osmium Flasher.

Usage:
    make-flasher-manifest.py <version> <image.img.xz> <base_url> <out.json>

Same shape as the PC one (make-iso-manifest.py in the x86 repository):
``tag_name`` plus ``assets[]`` with ``browser_download_url`` and ``size``.
``raw_size`` is the size of the disk the image unpacks to, which is what has to
fit on the card.
"""
import json
import os
import subprocess
import sys


def xz_raw_size(path):
    """Uncompressed size from the .xz index."""
    out = subprocess.run(["xz", "--robot", "--list", path], check=True,
                         capture_output=True, text=True).stdout
    for line in out.splitlines():
        cols = line.split("\t")
        if cols[0] == "totals" and len(cols) > 4:
            return int(cols[4])
    sys.exit(f"could not read the uncompressed size of {path}")


def main():
    if len(sys.argv) != 5:
        sys.exit(__doc__)
    version, image, base, out = sys.argv[1:]
    name = os.path.basename(image)
    assets = []
    # The signature is what makes the digest trustworthy, and the flasher
    # refuses an image without it: a missing file is fatal here.
    for suffix in ("", ".sha256", ".sha256.sig"):
        if not os.path.exists(image + suffix):
            sys.exit(f"missing required asset: {image + suffix}")
        entry = {
            "name": name + suffix,
            "browser_download_url": f"{base.rstrip('/')}/{name}{suffix}",
            "size": os.path.getsize(image + suffix),
        }
        if not suffix:
            entry["raw_size"] = xz_raw_size(image)
        assets.append(entry)
    with open(out, "w") as f:
        json.dump({"tag_name": version, "name": version, "body": "", "assets": assets},
                  f, indent=2)
    print(f"wrote {out}")


if __name__ == "__main__":
    main()

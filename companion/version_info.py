"""Writes the Windows version details (Properties > Details) that PyInstaller puts in the exe.

Usage: python companion/version_info.py 1.0.17 version_info.txt
"""

import re
import sys

m = re.match(r"^(\d+)\.(\d+)\.(\d+)$", sys.argv[1])
version = sys.argv[1]
numbers = tuple(int(x) for x in m.groups()) + (0,) if m else (0, 0, 0, 0)

fields = {
    "CompanyName": "Auction Avatar",
    "FileDescription": "Auction Avatar companion app",
    "FileVersion": version,
    "InternalName": "AuctionAvatar",
    "OriginalFilename": "AuctionAvatar.exe",
    "ProductName": "Auction Avatar",
    "ProductVersion": version,
    "Comments": "Source code: https://github.com/funnygooberman/AuctionAvatar",
}
strings = ",\n      ".join(f"StringStruct({k!r}, {v!r})" for k, v in fields.items())

with open(sys.argv[2], "w", encoding="utf-8") as f:
    f.write(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={numbers}, prodvers={numbers}, mask=0x3f, flags=0x0,
                    OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      {strings}])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
""")

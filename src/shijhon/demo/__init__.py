"""The demo catalog: netlabel releases at the Internet Archive under Creative Commons
licenses, an add-on served inside Shijhon (``delivery.inprocess``) at its own address,
``ADDRESS``.

A new installation's Add-ons page shows its address (``MANIFEST``) as the first add-on to
add; it is added and used like any add-on, and the rest of Shijhon sees an ordinary
add-on with a catalog and audio. It answers the add-on protocol with the full-catalog
extension (``addon``) from the Archive's public API (``archive``), whose requests it paces
and keeps for a while. The licenses it uses are listed in
``archive.license_of``; a license is the uploader's declaration, which neither the Internet
Archive nor Shijhon verifies.
"""

from __future__ import annotations

NAME = "Demo add-on (Internet Archive)"
SERVICE_ID = "shijhon.demo.internet-archive-netlabels"
HOST = "demo.shijhon.invalid"
ADDRESS = f"https://{HOST}"
MANIFEST = f"{ADDRESS}/manifest.json"

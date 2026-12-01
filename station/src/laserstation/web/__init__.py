"""The web page: a third service beside the station and the fetcher, with no laser.

Phones and laptops on the home network use it to design what to engrave
(text, shapes, stamps, drawing, an imported SVG), preview exactly what will burn, pick a
material, queue, cancel and follow jobs, and read the station's state in the station's own
words. The contract is ``docs/superpowers/specs/contracts/web.md``.

It reaches the station only through the spool (``laserstation.spool``, as the fetcher does) and
two files it may read: the station's status in the run folder and a private copy of
``station.toml``. Artwork is converted in a short-lived child process (``web.child``), never in
the server. Nothing here can start, arm or fire the laser: only the pedal at the machine does.

This file imports nothing, so importing one module of the package loads only what it needs.
"""

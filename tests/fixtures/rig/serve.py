"""Run python3 -m http.server without its reverse DNS lookup.

HTTPServer.server_bind calls socket.getfqdn between bind and listen. On the
macOS CI runners that lookup takes 35 s, so the server listens too late.
"""

import runpy
import socket

socket.getfqdn = lambda name="": name or "localhost"
runpy.run_module("http.server", run_name="__main__", alter_sys=True)

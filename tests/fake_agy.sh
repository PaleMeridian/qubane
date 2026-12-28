#!/bin/sh
# A stand-in for the command "agy", for tests of the sign-in: names a page, and is signed in when that page comes back.
case "$*" in
  "login --status") if [ -e /data/signed ]; then echo "Signed in as me@example.com"; else echo "Error: not signed in"; exit 1; fi ;;
  login)
    printf "Opening your browser to sign in with Google...\n\n  https://accounts.google.com/o/oauth2/auth?redirect_uri=http%%3A%%2F%%2Flocalhost%%3A47114%%2Fauth%%2Fcallback\n\n"
    python3 -c "
import http.server
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b'You can close this')
http.server.HTTPServer(('127.0.0.1', 47114), H).handle_request()" 2>/dev/null
    touch /data/signed ;;
  logout) rm -f /data/signed ;;
esac

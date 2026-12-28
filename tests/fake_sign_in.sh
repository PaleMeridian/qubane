#!/bin/sh
# A stand-in for the command "claude", for tests of the sign-in: opens a page, and is signed in when that page comes back.
case "$2" in
  login)
    echo "Opening browser to sign in"
    "$BROWSER" "https://claude.example/authorize?redirect_uri=http%3A%2F%2Flocalhost%3A47113%2Fcallback"
    python3 -c "
import http.server
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b'You can close this')
http.server.HTTPServer(('127.0.0.1', 47113), H).handle_request()" 2>/dev/null
    mkdir -p /data/claude && echo secret > /data/claude/.credentials.json ;;
  status) if [ -e /data/claude/.credentials.json ]; then echo '{"loggedIn": true, "email": "me@example.com", "subscriptionType": "max"}'; else echo '{"loggedIn": false}'; exit 1; fi ;;
  logout) rm -f /data/claude/.credentials.json ;;
esac

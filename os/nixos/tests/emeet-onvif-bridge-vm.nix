# Boot the emeet modules (emeet-pixyd without a camera and emeet-onvif-bridge)
# in a VM: the device creates its own password, both bridge services start
# with it, and ONVIF, snapshots and RTSP ask for it. The device also creates
# its Frigate login key; the follower stays off until the device-local file
# exists, then logs in over HTTPS to a stand-in for authentik and Frigate on a
# second node. The LAN allowlist needs a Raspberry Pi board (base.nix); the
# emeet-onvif-bridge check evaluates it.
{ emeet-pixyd, emeet-onvif-bridge }:
{ hostPkgs, ... }:
let
  # A test CA and a certificate for the node "frigate", made at build time.
  certs = hostPkgs.runCommand "pi-forge-test-certs" { nativeBuildInputs = [ hostPkgs.openssl ]; } ''
    mkdir $out && cd $out
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 \
      -keyout ca.key -out ca.pem -subj /CN=pi-forge-test-ca 2>/dev/null
    openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
      -keyout frigate.key -out frigate.csr -subj /CN=frigate 2>/dev/null
    printf 'subjectAltName=DNS:frigate\n' > ext
    openssl x509 -req -in frigate.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 3650 \
      -extfile ext -out frigate.pem 2>/dev/null
  '';
  tokenUrl = "https://frigate/application/o/token/";
  clientId = "pi-forge-test";
  # The token endpoint (client credentials with an ES256 client assertion,
  # checked against the Pi's public JWK, copied to /run/frigate-jwt.pub.jwk)
  # and Frigate's GET /api/config behind it. /stats counts what it served.
  fakeFrigate = hostPkgs.writeText "fake-frigate.py" ''
    import base64, http.server, json, secrets, ssl, time, urllib.parse
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, utils

    tokens = {}
    stats = {"tokens": 0, "refused": 0, "configs": 0}

    def b64d(s):
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))

    def verify(assertion):
        jwk = json.load(open("/run/frigate-jwt.pub.jwk"))
        num = lambda k: int.from_bytes(b64d(jwk[k]), "big")
        pub = ec.EllipticCurvePublicNumbers(num("x"), num("y"), ec.SECP256R1()).public_key()
        h, p, sig = assertion.split(".")
        raw = b64d(sig)
        der = utils.encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
        pub.verify(der, (h + "." + p).encode(), ec.ECDSA(hashes.SHA256()))
        header, claims = json.loads(b64d(h)), json.loads(b64d(p))
        assert header["alg"] == "ES256" and header["kid"] == jwk["kid"], header
        assert claims["iss"] == claims["sub"] == "${clientId}", claims
        assert claims["aud"] == "${tokenUrl}", claims

    class H(http.server.BaseHTTPRequestHandler):
        def reply(self, code, body=None):
            # With a length, clients need not read to the end of the
            # connection, which ssl closes without a TLS close_notify.
            data = b"" if body is None else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            if self.path != "/application/o/token/":
                return self.reply(404)
            form = urllib.parse.parse_qs(self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode())
            try:
                assert form["grant_type"] == ["client_credentials"] and form["client_id"] == ["${clientId}"], form
                verify(form["client_assertion"][0])
            except Exception as e:
                stats["refused"] += 1
                print("assertion refused:", repr(e), flush=True)
                return self.reply(401, {"error": "invalid_client"})
            token = secrets.token_hex(16)
            tokens[token] = time.time() + 60
            stats["tokens"] += 1
            self.reply(200, {"access_token": token, "token_type": "Bearer", "expires_in": 60})

        def do_GET(self):
            if self.path == "/stats":
                return self.reply(200, stats)
            if self.path != "/api/config":
                return self.reply(404)
            auth = self.headers.get("Authorization", "")
            if not (auth.startswith("Bearer ") and tokens.get(auth[7:], 0) > time.time()):
                return self.reply(401)
            stats["configs"] += 1
            self.reply(200, {"cameras": {"pixy": {"enabled": True}}})

    server = http.server.HTTPServer(("0.0.0.0", 443), H)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("${certs}/frigate.pem", "${certs}/frigate.key")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()
  '';
in
{
  name = "pi-forge-emeet-onvif-bridge";
  requiredFeatures.kvm = false;
  globalTimeout = 10 * 60;

  node.specialArgs = { inherit emeet-pixyd emeet-onvif-bridge; };

  nodes.pi =
    { lib, pkgs, ... }:
    {
      imports = [
        ../modules/emeet-pixyd.nix
        ../modules/emeet-onvif-bridge.nix
      ];

      # Declared by base.nix, which needs a Raspberry Pi board.
      options.services.pi-forge = {
        lanOnlyPorts = lib.mkOption { type = lib.types.listOf lib.types.port; };
        frigateOnlyPorts = lib.mkOption { type = lib.types.attrsOf lib.types.anything; };
      };

      config = {
        virtualisation.cores = 2;
        environment.systemPackages = [
          pkgs.curl
          pkgs.openssl
        ];
        # The home deployment's Frigate has a public certificate; here the
        # test CA stands for it.
        security.pki.certificateFiles = [ "${certs}/ca.pem" ];
      };
    };

  # Stands for the authentik and Frigate hosts, reached over HTTPS.
  nodes.frigate =
    { pkgs, ... }:
    {
      networking.firewall.allowedTCPPorts = [ 443 ];
      environment.systemPackages = [ pkgs.curl ];
      systemd.services.fake-frigate = {
        wantedBy = [ "multi-user.target" ];
        serviceConfig.ExecStart = "${pkgs.python3.withPackages (ps: [ ps.cryptography ])}/bin/python3 ${fakeFrigate}";
      };
    };

  testScript = ''
    import base64
    import hashlib
    import json
    import re
    import shlex

    password_file = "/var/lib/pi-forge/onvif-password"
    key_file = "/var/lib/pi-forge/frigate-jwt.key"
    jwk_file = "/var/lib/pi-forge/frigate-jwt.pub.jwk"
    follower_file = "/var/lib/pi-forge/frigate-follower.env"

    def frigate_stats():
        return json.loads(frigate.succeed("curl -sS -k https://127.0.0.1/stats"))

    def bridge_log():
        return pi.succeed("journalctl -b -u emeet-onvif-bridge.service --no-pager -o cat")
    snapshot = "http://127.0.0.1:8000/onvif/snapshot.jpg"

    def snapshot_status(credentials=None):
        auth = "" if credentials is None else "--digest -u " + shlex.quote(credentials) + " "
        # A timeout (no frame without a camera) prints 000.
        return pi.succeed(
            "curl -s -o /dev/null -m 20 -w '%{http_code}' " + auth + snapshot + " || true"
        ).strip()

    start_all()
    frigate.wait_for_unit("fake-frigate.service")
    pi.wait_for_unit("multi-user.target")
    pi.wait_for_unit("emeet-onvif-bridge-password.service")
    pi.wait_for_unit("emeet-onvif-bridge-go2rtc.service")
    pi.wait_for_unit("emeet-onvif-bridge.service")
    for port in (8000, 8554, 1984):
        pi.wait_for_open_port(port)

    with subtest("the device has its own password, readable by root only"):
        assert pi.succeed(f"stat -c '%U:%G %a' {password_file}").strip() == "root:root 600"
        password = pi.succeed(f"cat {password_file}").strip()
        assert re.fullmatch(r"[A-Za-z0-9_-]{24}", password), "not 24 base64url characters"

    with subtest("the password is kept when the unit runs again"):
        # Both services require the unit, so systemd restarts them with it.
        pi.succeed("systemctl restart emeet-onvif-bridge-password.service")
        assert pi.succeed(f"cat {password_file}").strip() == password, "the password changed"
        pi.wait_for_unit("emeet-onvif-bridge-go2rtc.service")
        pi.wait_for_unit("emeet-onvif-bridge.service")
        for port in (8000, 8554, 1984):
            pi.wait_for_open_port(port)

    with subtest("ONVIF and RTSP on every address, go2rtc's API on loopback only"):
        listening = pi.succeed("ss -ltnH")
        print(listening)
        assert re.search(r"(\*|0\.0\.0\.0|\[::\]):8000 ", listening), "ONVIF does not listen on all addresses"
        assert re.search(r"(\*|0\.0\.0\.0|\[::\]):8554 ", listening), "RTSP does not listen on all addresses"
        assert re.search(r"127\.0\.0\.1:1984 ", listening), "go2rtc's API is not on loopback"
        assert not re.search(r"(\*|0\.0\.0\.0|\[::\]):1984 ", listening), "go2rtc's API is not loopback only"

    with subtest("ONVIF answers"):
        out = pi.succeed(
            "curl -fsS -m 20 -H 'Content-Type: application/soap+xml' --data-binary "
            + shlex.quote(
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
                '<s:Body><GetSystemDateAndTime xmlns="http://www.onvif.org/ver10/device/wsdl"/></s:Body></s:Envelope>'
            )
            + " http://127.0.0.1:8000/onvif/device_service"
        )
        assert "GetSystemDateAndTimeResponse" in out, out

    with subtest("snapshots need the device's password"):
        assert snapshot_status() == "401"
        assert snapshot_status("onvif:wrong") == "401"
        # Without a camera there is no frame, but the password is accepted.
        assert snapshot_status("onvif:" + password) != "401"

    with subtest("the password stays out of units and command lines"):
        pi.fail("grep -rlF " + shlex.quote(password) + " /etc/systemd/system/")
        pi.fail("cat /proc/[0-9]*/cmdline | tr '\\0' ' ' | grep -F -f " + password_file)

    with subtest("the device has its own Frigate login key, readable by root only"):
        pi.wait_for_unit("emeet-onvif-bridge-frigate-key.service")
        assert pi.succeed(f"stat -c '%U:%G %a' {key_file}").strip() == "root:root 600"
        assert pi.succeed(f"stat -c '%U:%G %a' {jwk_file}").strip() == "root:root 644"
        pi.succeed(f"openssl pkey -in {key_file} -noout -text | grep -q 'NIST CURVE: P-256'")
        jwk = json.loads(pi.succeed(f"cat {jwk_file}"))
        assert jwk["kty"] == "EC" and jwk["crv"] == "P-256", jwk
        assert "d" not in jwk, "the JWK holds the private key"
        # RFC 7638 thumbprint as the kid.
        canonical = json.dumps({k: jwk[k] for k in ("crv", "kty", "x", "y")}, separators=(",", ":"), sort_keys=True)
        thumbprint = base64.urlsafe_b64encode(hashlib.sha256(canonical.encode()).digest()).rstrip(b"=").decode()
        assert jwk["kid"] == thumbprint, (jwk["kid"], thumbprint)
        key_hash = pi.succeed(f"sha256sum {key_file}").split()[0]

    with subtest("the key is kept when the unit runs again"):
        pi.succeed("systemctl restart emeet-onvif-bridge-frigate-key.service")
        assert pi.succeed(f"sha256sum {key_file}").split()[0] == key_hash, "the key changed"
        assert json.loads(pi.succeed(f"cat {jwk_file}")) == jwk, "the JWK changed"
        pi.wait_for_unit("emeet-onvif-bridge.service")
        pi.wait_for_open_port(8000)

    with subtest("the private key stays out of units, command lines and the journal"):
        pi.succeed(f"sed -n 2p {key_file} > /run/keyline")
        pi.fail("grep -rlF -f /run/keyline /etc/systemd/system/")
        pi.fail("cat /proc/[0-9]*/cmdline | tr '\\0' ' ' | grep -F -f /run/keyline")
        pi.fail("journalctl -b --no-pager -o cat | grep -F -f /run/keyline")
        pi.succeed("rm /run/keyline")

    with subtest("the follower stays off without the device-local file"):
        pi.succeed(f"test ! -e {follower_file}")
        pi.succeed("sleep 5")
        assert "privacy follows Frigate's camera switch" not in bridge_log()
        assert frigate_stats() == {"tokens": 0, "refused": 0, "configs": 0}, frigate_stats()

    with subtest("with the file, the bridge logs in to Frigate over HTTPS with the key"):
        frigate.succeed("printf %s " + shlex.quote(json.dumps(jwk)) + " > /run/frigate-jwt.pub.jwk")
        pi.succeed(
            f"install -m 0600 /dev/stdin {follower_file} <<'EOF'\n"
            "EMEET_ONVIF_BRIDGE_FRIGATE_URL=https://frigate\n"
            "EMEET_ONVIF_BRIDGE_FRIGATE_TOKEN_URL=${tokenUrl}\n"
            "EMEET_ONVIF_BRIDGE_FRIGATE_CLIENT_ID=${clientId}\n"
            "EMEET_ONVIF_BRIDGE_FRIGATE_CAMERA=pixy\n"
            "EOF"
        )
        pi.succeed("systemctl restart emeet-onvif-bridge.service")
        pi.wait_until_succeeds(
            "journalctl -b -u emeet-onvif-bridge.service -o cat | grep -qF \"privacy follows Frigate's camera switch\"",
            timeout=60,
        )
        frigate.wait_until_succeeds(
            "curl -sS -k https://127.0.0.1/stats | grep -q '\"configs\": [1-9]'", timeout=60
        )
        stats = frigate_stats()
        print("fake Frigate:", stats)
        assert stats["tokens"] >= 1 and stats["refused"] == 0, stats
  '';
}

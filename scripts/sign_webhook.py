"""Sign a webhook body with the mock provider secret so it can be replayed against a local server.

    python -m scripts.sign_webhook body.json                      # print the header value
    python -m scripts.sign_webhook body.json --url http://127.0.0.1:8000/api/webhooks/mock

Reads the first secret in MOCK_PROVIDER_WEBHOOK_SECRETS (the newest). Local development only.
"""
import argparse
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from app.provider import SIGNATURE_HEADER, sign_payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("body_file", help="file holding the exact JSON body to sign")
    parser.add_argument("--url", help="POST the signed body to this URL (localhost only)")
    args = parser.parse_args()
    secret = os.environ.get("MOCK_PROVIDER_WEBHOOK_SECRETS", "").split(",")[0].strip()
    if not secret:
        print("Set MOCK_PROVIDER_WEBHOOK_SECRETS first.", file=sys.stderr)
        return 2
    if args.url and urllib.parse.urlparse(args.url).hostname not in ('127.0.0.1', 'localhost', '::1'):
        print('--url must point at localhost.', file=sys.stderr)
        return 2
    body = open(args.body_file, "rb").read()
    signature = sign_payload(body, secret, int(time.time()))
    if not args.url:
        print(f"{SIGNATURE_HEADER}: {signature}")
        return 0
    request = urllib.request.Request(args.url, data=body, headers={SIGNATURE_HEADER: signature,
                                                                  "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            print(response.status, response.read().decode())
    except urllib.error.HTTPError as exc:
        print(exc.code, exc.read().decode())
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

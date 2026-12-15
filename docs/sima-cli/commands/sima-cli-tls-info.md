# `sima-cli tls-info`

Show the TLS libraries sima-cli uses and what HTTPS endpoints negotiate.

Parent command: [`sima-cli`](./sima-cli.md)

## Usage

```bash
sima-cli tls-info [OPTIONS]
```

## Options

| Name | Description |
| --- | --- |
| `--probe` | Handshake with this https:// URL and report the negotiated protocol, cipher, key-exchange group and certificate. Repeat for several endpoints. |
| `--timeout` | Seconds to wait for each probe. (default: 10.0) |
| `--json` | Print JSON instead of text. |

## Arguments

None.

## Full Help

```text
Usage: sima-cli tls-info [OPTIONS]

  Show the TLS libraries sima-cli uses and what HTTPS endpoints negotiate.

  Reports the Python build, the TLS library it links, the requests and urllib3
  versions, the CA bundle and proxy settings (credentials redacted), and the
  TLS policy sima-cli applies: TLS 1.2 at least, TLS 1.3 when both sides
  support it. With --probe, connects directly to each endpoint and reports
  what was negotiated. The key-exchange group, and with it post-quantum
  status, is reported only when this Python can read it; otherwise it is
  "unknown". Some sima-cli clients ignore REQUESTS_CA_BUNDLE and the proxy
  variables; when a CA bundle variable is set, each probe is also checked
  against certifi alone, as those clients see it. Exits with status 1 when a
  probe fails.

Options:
  --probe URL            Handshake with this https:// URL and report the
                         negotiated protocol, cipher, key-exchange group and
                         certificate. Repeat for several endpoints.
  --timeout FLOAT RANGE  Seconds to wait for each probe.  [default: 10.0; x>0]
  --json                 Print JSON instead of text.
  --help                 Show this message and exit.
```

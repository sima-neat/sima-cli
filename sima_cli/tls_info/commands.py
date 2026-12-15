"""`sima-cli tls-info`: the TLS stack behind sima-cli, and what an endpoint negotiates with it."""

import json
import sys

import click

from .diagnostics import TRUST_ENV_FALSE_CLIENTS, UNKNOWN, parse_probe_url, probe, runtime_identity

GROUP_NOTE = ("Key-exchange group is unknown: this Python cannot report it (SSLSocket.group needs Python 3.15+). "
              "TLS 1.3 or an AES cipher does not imply post-quantum key exchange.")


def _echo_identity(identity):
    python = identity["python"]
    click.echo("sima-cli        {}".format(identity["sima_cli"]))
    click.echo("Python          {} {} ({})".format(python["implementation"], python["version"], python["executable"]))
    click.echo("Platform        {}".format(python["platform"]))
    click.echo("TLS library     {}".format(identity["ssl"]["library"]))
    click.echo("TLS 1.3         {}".format("available" if identity["ssl"]["has_tls_1_3"] else "not available"))
    http = identity["http"]
    click.echo("requests        {}  urllib3 {}  certifi {}".format(
        http["requests"], http["urllib3"], http["certifi"] or "not installed"))
    policy = identity["policy"]
    click.echo("Policy          minimum {}, maximum {}".format(policy["minimum_tls"], policy["maximum_tls"]))
    click.echo("CA bundle       {}".format(identity["trust"]["default_ca_bundle"]))
    for name, value in identity["trust"]["overrides"].items():
        click.echo("  {}={}".format(name, value))
    for name, value in identity["trust"]["ignored_by_requests"].items():
        click.echo("  {}={} (ignored by requests; used by urllib, pip and git)".format(name, value))
    if identity["proxies"]:
        click.echo("Proxies")
        for name, value in identity["proxies"].items():
            click.echo("  {}={}".format(name, value))


def _ignoring_clients():
    return ", ".join(TRUST_ENV_FALSE_CLIENTS)


def _echo_probe(result):
    click.echo("")
    click.echo("Probe {} ({})".format(result["origin"], result["connection"]))
    if result["proxy"]:
        click.echo("  Clients that honor the proxy settings reach this host through {}, and the session "
                   "through it may be terminated by the proxy.".format(result["proxy"]))
        click.echo("  Clients that ignore them ({}) connect directly, as this probe does.".format(_ignoring_clients()))
    ignoring = result.get("ignoring_environment")
    if ignoring:
        outcome = "OK" if ignoring["ok"] else "Failed ({}): {}".format(
            ignoring["error"]["kind"], ignoring["error"]["message"])
        click.echo("  Clients that ignore REQUESTS_CA_BUNDLE and CURL_CA_BUNDLE ({}) verify against {}: {}".format(
            _ignoring_clients(), ignoring["ca_bundle"], outcome))
    if not result["ok"]:
        click.echo("  Failed ({}): {}".format(result["error"]["kind"], result["error"]["message"]))
        if result["proxy"] and result["error"]["kind"] in ("connection_failed", "timeout", "name_resolution"):
            click.echo("  The probe connects directly; clients that use the proxy above may still reach "
                       "this host.")
        return
    click.echo("  Protocol      {}".format(result["tls_version"]))
    click.echo("  Cipher        {}".format(result["cipher"]))
    click.echo("  Key exchange  {}".format(result["key_exchange_group"]))
    click.echo("  Post-quantum  {}".format(result["post_quantum_key_exchange"]))
    certificate = result.get("certificate")
    if certificate:
        click.echo("  Certificate   {} ({}, {}), expires {}".format(
            certificate["subject"], certificate["public_key"],
            certificate["signature_algorithm"], certificate["not_after"]))
        click.echo("  Issuer        {}".format(certificate["issuer"]))
    if result["key_exchange_group"] == UNKNOWN:
        click.echo("  " + GROUP_NOTE)


@click.command("tls-info")
@click.option("--probe", "probe_urls", multiple=True, metavar="URL",
              help="Handshake with this https:// URL and report the negotiated protocol, cipher, "
                   "key-exchange group and certificate. Repeat for several endpoints.")
@click.option("--timeout", default=10.0, show_default=True, type=click.FloatRange(min=0, min_open=True),
              help="Seconds to wait for each probe.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Print JSON instead of text.")
def tls_info(probe_urls, timeout, as_json):
    """Show the TLS libraries sima-cli uses and what HTTPS endpoints negotiate.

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
    """
    for url in probe_urls:
        try:
            parse_probe_url(url)
        except ValueError as exc:  # not https://, no host, or a bad port
            raise click.BadParameter("{!r}: {}".format(url, exc), param_hint="--probe")
    identity = runtime_identity()
    results = [probe(url, timeout=timeout) for url in probe_urls]
    if as_json:
        click.echo(json.dumps({"runtime": identity, "probes": results}, indent=2))
    else:
        _echo_identity(identity)
        for result in results:
            _echo_probe(result)
    if not all(result["ok"] for result in results):
        sys.exit(1)


def register_tls_info_commands(main):
    main.add_command(tls_info)

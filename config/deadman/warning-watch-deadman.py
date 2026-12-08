#!/usr/bin/env python3
"""Off-box dead-man for warning.watch.

The box's own watchdog cannot report the box being gone. This runs on another
machine every two minutes, fetches the public status, and pages a public
ntfy.sh topic. It names two conditions and never calls one by the other's name.

Down: the site does not answer. Three consecutive fetch failures, non-200s or
unparseable payloads (one is the network; two in a row have been Cloudflare
520s that cleared by the third run, 5 and 8 Dec 2026). Urgent.

Stalled: the site answers and its newest aircraft refresh pass is more than
STALE_MINUTES old. A pass starts every two minutes and stamps itself whether
or not the ADS-B Exchange archive answered, so a missing pass or two is a
deploy holding the lock and seven are a stall. High. It reads the pass, not
the newest sample: an archive that will not answer is the box watchdog's
page, not a stall.

It pages on the transition, again when a stall becomes an outage, every
REPAGE_HOURS while either holds, and sends one recovery note.

A page ntfy.sh refuses leaves the paging state as it was, is recorded as
publishError in the state file and the journal, fails the run, and is tried
again on the next run, so the page lands at the first accepted run. The page
goes over IPv4: ntfy.sh meters an anonymous publisher at 250 messages a
rolling day per address (an IPv6 publisher by its /64), and this machine's
IPv6 address spends its day on its own ntfy server's upstream poll requests,
which on 2-3 Dec 2026 held the 00:27 UTC re-page of an outage to 07:05 UTC;
the IPv4 address is a visitor of its own that nothing else here publishes from.

Environment: DEADMAN_NTFY_URL (required, the full topic URL; keep the topic
name out of any public repo), DEADMAN_STATUS_URL, DEADMAN_STATE (state file).
"""
import calendar
import contextlib
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request

STATUS_URL = os.environ.get("DEADMAN_STATUS_URL", "https://warning.watch/api/status")
NTFY_URL = os.environ.get("DEADMAN_NTFY_URL", "").strip()
STATE_PATH = os.environ.get("DEADMAN_STATE", os.path.expanduser("~/.local/state/warning-watch-deadman.json"))
SAMPLE_MINUTES = 2  # warning-watch-refresh.timer
STALE_MINUTES = 14
FAILURES_TO_PAGE = 3
REPAGE_HOURS = 6


def probe():
    """Return None when alive, else (kind, reason) with kind 'down' or 'stalled'."""
    try:
        request = urllib.request.Request(STATUS_URL, headers={"User-Agent": "warning-watch-deadman/1 (off-box liveness probe)"})
        with urllib.request.urlopen(request, timeout=25) as response:
            body = response.read()
            if response.status != 200:
                return "down", f"HTTP {response.status}"
    except Exception as error:  # noqa: BLE001 - any failure is the same fact
        return "down", f"fetch failed: {type(error).__name__}: {error}"[:200]
    try:
        payload = json.loads(body)
        newest = payload["archive"]["lastAttemptAt"]
        age_minutes = (time.time() - calendar.timegm(time.strptime(newest[:19], "%Y-%m-%dT%H:%M:%S"))) / 60
    except Exception as error:  # noqa: BLE001
        return "down", f"status unreadable: {type(error).__name__}: {error}"[:200]
    if age_minutes > STALE_MINUTES:
        return "stalled", f"newest aircraft refresh pass was {age_minutes:.0f} min ago"
    return None


@contextlib.contextmanager
def over_ipv4():
    """Resolve A records only while publishing: the IPv4 address is a visitor of its own at ntfy.sh (module docstring)."""
    resolve = socket.getaddrinfo

    def ipv4(host, port, family=0, *rest, **named):
        return resolve(host, port, socket.AF_INET, *rest, **named)

    socket.getaddrinfo = ipv4
    try:
        yield
    finally:
        socket.getaddrinfo = resolve


def page(title, body, priority, tags):
    request = urllib.request.Request(
        NTFY_URL,
        data=body.encode(),
        headers={"Title": title, "Priority": priority, "Tags": tags},
        method="POST",
    )
    with over_ipv4(), urllib.request.urlopen(request, timeout=25) as response:
        if response.status != 200:
            raise RuntimeError(f"ntfy publish failed: HTTP {response.status}")


def describe(error):
    """One line naming the refusal; ntfy.sh's body says which limit (e.g. 'limit reached: daily message quota reached')."""
    if isinstance(error, urllib.error.HTTPError):
        body = error.read().decode(errors="replace")
        try:
            detail = json.loads(body).get("error") or body
        except ValueError:
            detail = body
        return f"HTTP {error.code}: {detail}"[:200]
    return f"{type(error).__name__}: {error}"[:200]


def main():
    if not NTFY_URL:
        print("DEADMAN_NTFY_URL is not set", file=sys.stderr)
        return 2
    try:
        with open(STATE_PATH) as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        state = {}
    now = time.time()
    verdict = probe()
    kind, reason = verdict if verdict else (None, None)
    failures = state.get("failures", 0) + 1 if verdict else 0
    down_since = state.get("downSince")
    paged_at = state.get("pagedAt")
    paged_kind = state.get("pagedKind")

    notice = None
    if verdict:
        down_since = down_since or now
        if failures >= FAILURES_TO_PAGE:
            age_min = (now - down_since) / 60
            escalated = kind == "down" and paged_kind == "stalled"
            if paged_at is None or escalated or now - paged_at >= REPAGE_HOURS * 3600:
                if kind == "down":
                    notice = (
                        f"warning.watch is DOWN ({age_min:.0f} min, seen from off-box)",
                        f"{reason}\nThe box's own watchdog cannot report this. Check the Hetzner box, the tunnel and warning-watch.service.",
                        "urgent",
                        "rotating_light",
                    )
                else:
                    notice = (
                        "warning.watch is up, aircraft sampling stalled",
                        f"The site answers; {reason}, and one starts every {SAMPLE_MINUTES}.\nCheck warning-watch-refresh.timer and its last run on the box.",
                        "high",
                        "warning",
                    )
    elif paged_at is None:
        down_since = None
    else:
        outage_min = (now - down_since) / 60 if down_since else 0
        if paged_kind == "down":
            notice = ("warning.watch is back", f"Answering again after about {outage_min:.0f} min.", "default", "white_check_mark")
        else:
            notice = ("warning.watch aircraft sampling resumed", f"Passes are ending again after about {outage_min:.0f} min.", "default", "white_check_mark")

    publish_error = None
    if notice:
        try:
            page(*notice)
        except Exception as error:  # noqa: BLE001 - the refusal is recorded, the paging state holds, the next run tries again
            publish_error = describe(error)
        else:
            if verdict:
                paged_at, paged_kind = now, kind
            else:
                down_since = paged_at = paged_kind = None

    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w") as handle:
        json.dump(
            {
                "failures": failures,
                "downSince": down_since,
                "pagedAt": paged_at,
                "pagedKind": paged_kind,
                "checkedAt": now,
                "kind": kind,
                "reason": reason,
                "publishError": publish_error,
                "publishFailedAt": now if publish_error else None,
            },
            handle,
        )
    print(
        json.dumps(
            {
                "alive": verdict is None,
                "kind": kind,
                "reason": reason,
                "failures": failures,
                "paged": paged_at is not None,
                "published": None if notice is None else publish_error is None,
                "publishError": publish_error,
            }
        )
    )
    return 1 if publish_error else 0


if __name__ == "__main__":
    sys.exit(main())

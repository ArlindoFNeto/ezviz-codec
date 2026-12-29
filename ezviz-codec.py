#!/usr/bin/env python3
"""Inspect and adjust EZVIZ C1C, H3c and H8c cameras on Linux x86-64.

Select one stream at a time. Only --apply and --restore can write to the
camera, and both require confirmation. Use the local admin password.
"""

import argparse
import base64
import ctypes as C
import getpass
import hashlib
import ipaddress
import json
import math
import os
import platform
import re
import resource
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unicodedata
import urllib.error as ue
import urllib.request as ur
import warnings
import xml.etree.ElementTree as ET
import zipfile
from copy import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from enum import IntEnum
from itertools import zip_longest
from pathlib import Path, PurePosixPath
from typing import NamedTuple
from urllib.parse import quote, urlsplit

TITLE = "EZVIZ Codec 2.10"
ENV_FILE = Path(__file__).resolve().with_name(".env")


# Terminal output


def styled(text, color):
    if not sys.stdout.isatty() or "NO_COLOR" in os.environ or os.getenv("TERM") == "dumb":
        return text
    return f"\033[{color}m{text}\033[0m"


def heading(text):
    print("\n" + styled(wrapped(text), "1;36"))


def success(text):
    print("\n" + styled(wrapped(text), "1;32"))


def warn(text):
    print(styled("Warning", "1;33"), " | ", wrapped(text, indent=12))


def wrapped(text, indent=0):
    """Indent continuation lines without counting color codes as visible cells."""
    width = max(2, shutil.get_terminal_size().columns - indent)
    if text_width(text) > width and "  |  " in text:
        text = text.replace("  |  ", "\n", 1)
    return ("\n" + " " * indent).join(part.rstrip() for part in wrap_cell(text, width))


def note(text):
    print("  " + wrapped(text, indent=2))


def char_width(char):
    """Count terminal cells, including wide glyphs and combining accents."""
    if unicodedata.category(char) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def text_width(text):
    return len(text) if text.isascii() else sum(map(char_width, text))


def wrap_cell(text, width):
    """Wrap a plain-text cell at word boundaries, splitting long words only if needed."""
    if "\n" in text:
        for line in text.split("\n"):
            yield from wrap_cell(line, width)
        return
    if text_width(text) <= width:
        yield text
        return
    start = used = 0
    space = -1
    for i, char in enumerate(text):
        if char == " ":
            space = i
        used += char_width(char)
        if used > width:
            end = space if space > start else i
            yield text[start:end]
            start = end + 1 if end == space else end
            used = text_width(text[start : i + 1])
    yield text[start:]


def menu_key(key, count):
    # Pad the key before applying color so escape codes never affect the columns.
    return styled(f"[{key:>{len(str(count))}}]", "1;36")


def table(rows, *, numbered=False, gap="  |  ", widths=None, keep_last=False):
    """Align the columns across a group of rows, wrapping within each column."""
    rows = [tuple(map(str, row)) for row in rows]
    if not rows:
        return
    key_width = len(str(len(rows))) + 4 if numbered else 0
    if widths is None:
        columns = shutil.get_terminal_size().columns
        if columns < 70:
            gap = " | "
        widths = [
            max(text_width(line) for cell in column for line in cell.split("\n"))
            for column in zip(*rows, strict=True)
        ]
        available = columns - 2 - key_width - len(gap) * (len(widths) - 1)
        # Reserve atomic values such as IPv4 addresses, then fit short columns first.
        order = sorted(range(len(widths)), key=widths.__getitem__)
        if keep_last:
            order.remove(len(widths) - 1)
            available -= widths[-1]
        for n, i in enumerate(order):
            widths[i] = min(widths[i], max(2, available // (len(order) - n)))
            available -= widths[i]

    for number, row in enumerate(rows, 1):
        prefix = menu_key(number, len(rows)) + "  " if numbered else ""
        cells = [wrap_cell(value, width) for value, width in zip(row, widths, strict=True)]
        for line in zip_longest(*cells, fillvalue=""):
            padded = [value + " " * (width - text_width(value)) for value, width in zip(line, widths)]
            print(("  " + prefix + gap.join(padded)).rstrip())
            prefix = " " * key_width


def detail(label, value):
    """Keep values and continuation lines at the same indent across sections."""
    available = shutil.get_terminal_size().columns - 4
    width = min(20, max(2, available // 2))
    table([(label, value)], gap="  ", widths=(width, max(2, available - width)))


def changes(*rows):
    """Align the current values, arrows and proposed values."""
    width = max(text_width(str(before)) for _, before, _ in rows)
    for label, before, after in rows:
        detail(label, f"{str(before):<{width}} → {after}")


def show_sdk_fields(names):
    label = "SDK field" if len(names) == 1 else "SDK fields"
    if 24 + max(map(len, names)) <= shutil.get_terminal_size().columns:
        detail(label, "\n".join(names))
    else:
        note(label)
        for name in names:
            print("    " + wrapped(name, indent=4))


def prompt_text(label):
    hint = "[Enter to cancel] > "
    gap = "  " if text_width(label) + len(hint) + 2 <= shutil.get_terminal_size().columns else "\n"
    return styled(wrapped(label), "1") + gap + hint


def show_mode(args):
    if args.restore:
        mode = "Restore  |  Confirmation required"
    elif args.apply:
        mode = "Apply  |  Confirmation required"
    elif args.measure_gop:
        mode = "Measure GOP  |  Read-only"
    elif args.stream is not None:
        mode = "Preview  |  Read-only"
    else:
        mode = "Read-only check"
    gap = "  |  " if len(TITLE) + len(mode) + 5 <= shutil.get_terminal_size().columns else "\n"
    print(styled(TITLE, "1;36") + gap + wrapped(mode), flush=True)


# Match whole family identifiers. BC1C and C1HC are distinct from C1C.
MODEL_PATTERN = re.compile(
    r"^(?:CS[-_ ])?(?P<family>C1C|H3C|H8C)(?:[-_ (][A-Z0-9._() +/\-]+)?$",
    re.IGNORECASE | re.ASCII,
)
FAMILIES = {"C1C": "C1C", "H3C": "H3c", "H8C": "H8c"}
# EZVIZ lists only H.264 for these two revisions.
C1C_D0 = re.compile(r"^(?:CS-)?C1C-D0-1D[12]WFR(?:-BR)?$", re.IGNORECASE | re.ASCII)
# Only these specific revisions were observed without an advertised GOP range.
C1C_GOP_REVISIONS = {
    ("CS-C1C-D0-1D2WFR-BR", "V5.2.8 build 230707"),
    ("CS-C1C-E0-1E2WF-BR", "V5.3.2 build 250109"),
}
# Measured sizes apply only to the two revisions below.
H_SUB_NOMINAL = {1: (352, 240), 3: (704, 480)}
H_SUB_RTSP = {1: (512, 288), 3: (768, 432)}
H8C_230920 = ("CS-H8C-R100-1K2WKFL-BR", "V5.3.8 build 230920")
H3C_251021 = ("CS-H3C-R100-1K2WFL", "V5.3.8 build 251021")
H_SUBSTREAM_REVISIONS = {H8C_230920, H3C_251021}
# Keep GOP trial eligibility separate from resolution mappings.
H_GOP_REVISIONS = {H8C_230920, H3C_251021}
H264_PRIVATE, H264, H265 = 0, 1, 10
CODECS = (H264, H265)
READ_CODECS = (H264_PRIVATE, *CODECS)


def model_family(model):
    match = MODEL_PATTERN.fullmatch(model.strip())
    return FAMILIES[match["family"].upper()] if match else None


def same_variant(first, second):
    def canonical(value):
        key = re.sub(r"^CS[-_ ]", "", value.upper().strip())
        return key.split(" (")[0].removesuffix("-BR")

    a, b = canonical(first), canonical(second)
    return a == b or (model_family(a) == model_family(b) and (a in FAMILIES or b in FAMILIES))


def rtsp_codec(code):
    return H264 if code == H264_PRIVATE else code


def changes_allowed(model, current, formats):
    # Preserve private H.264 identifiers and exclude them as conversion targets.
    if current == H264_PRIVATE:
        return ()
    return tuple(
        c
        for c in CODECS
        if c in formats and c != current and not (c == H265 and C1C_D0.fullmatch(model))
    )


# Read-only ONVIF and RTSP access

SOAP = "http://www.w3.org/2003/05/soap-envelope"
DEV = "http://www.onvif.org/ver10/device/wsdl"
M1 = "http://www.onvif.org/ver10/media/wsdl"
M2 = "http://www.onvif.org/ver20/media/wsdl"
TT = "http://www.onvif.org/ver10/schema"
WS_BASE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-"
SEC = WS_BASE + "wssecurity-secext-1.0.xsd"
UT = WS_BASE + "wssecurity-utility-1.0.xsd"
for prefix, ns in [
    ("s", SOAP),
    ("tds", DEV),
    ("trt", M1),
    ("tr2", M2),
    ("tt", TT),
    ("wsse", SEC),
    ("wsu", UT),
]:
    ET.register_namespace(prefix, ns)


class CameraError(Exception):
    pass


class OnvifDenied(CameraError):
    """The ONVIF service rejected access. Stop trying alternative profiles."""


class MissingDeviceInfo(CameraError):
    """NET_DVR_GET_DEVICECFG_V40 returned incomplete device information."""


class NoOnvif(CameraError):
    """The identification service is unavailable without an authentication error."""


class RtspDenied(CameraError):
    pass


class UnknownSubstreamSize(CameraError):
    """Unrecognized substream size after checking the main stream and both codecs."""


def tag(ns, name):
    return "{" + ns + "}" + name


def add(root, ns, key, text=None, **attrs):
    el = ET.SubElement(root, tag(ns, key), attrs)
    if text is not None:
        el.text = str(text)
    return el


def val(root, path, default=""):
    if root is None:
        return default
    return (root.findtext("/".join("{*}" + part for part in path.split("/"))) or default).strip()


def b64(b):
    return base64.b64encode(b).decode("ascii")


class NoRedirect(ur.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


class Camera:
    def __init__(self, ip, port, user, password):
        self.ip, self.port = ip, port
        self.user, self.password = user, password
        self.urls = {DEV: f"http://{ip}:{port}/onvif/device_service"}
        self.offset = 0
        self.native = False
        self.no_onvif = False
        self.onvif_checked = False
        self.onvif = None
        self.binding = None

    def endpoint(self, ns, url):
        # Send the password and WSSE token only to the selected IP address.
        x = urlsplit(url)
        if x.scheme not in ("http", "https") or not x.path.startswith("/"):
            return
        port = x.port or (443 if x.scheme == "https" else self.port)
        self.urls[ns] = f"{x.scheme}://{self.ip}:{port}{x.path}"

    def call(self, ns, method, fields=(), auth=True):
        if method not in {
            "GetDeviceInformation",
            "GetServices",
            "GetSystemDateAndTime",
            "GetStreamUri",
            "GetProfiles",
            "GetVideoEncoderConfigurationOptions",
        }:
            raise CameraError("This ONVIF operation is outside the read-only allowlist.")
        env = ET.Element(tag(SOAP, "Envelope"))
        if auth:
            created = datetime.fromtimestamp(time.time() + self.offset, timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            nonce = os.urandom(20)
            digest = hashlib.sha1(nonce + created.encode() + self.password.encode()).digest()
            security = add(add(env, SOAP, "Header"), SEC, "Security")
            security.set(tag(SOAP, "mustUnderstand"), "1")
            token = add(security, SEC, "UsernameToken")
            add(token, SEC, "Username", self.user)
            add(
                token,
                SEC,
                "Password",
                b64(digest),
                Type=WS_BASE + "username-token-profile-1.0#PasswordDigest",
            )
            add(
                token,
                SEC,
                "Nonce",
                b64(nonce),
                EncodingType=WS_BASE + "soap-message-security-1.0#Base64Binary",
            )
            add(token, UT, "Created", created)
        op = add(add(env, SOAP, "Body"), ns, method)
        for item in fields:
            if isinstance(item, ET.Element):
                op.append(item)
            else:
                add(op, ns, *item)
        action = ns + "/" + method
        url = self.urls[ns]
        headers = {
            "Content-Type": f'application/soap+xml; charset=utf-8; action="{action}"',
            "SOAPAction": f'"{action}"',
        }
        req = ur.Request(url, ET.tostring(env, "utf-8", xml_declaration=True), headers)
        handlers = [ur.ProxyHandler({}), NoRedirect()]
        if auth:
            pw = ur.HTTPPasswordMgrWithDefaultRealm()
            pw.add_password(None, url, self.user, self.password)
            handlers.append(ur.HTTPDigestAuthHandler(pw))
        try:
            opener = ur.build_opener(*handlers)
            try:
                result = opener.open(req, timeout=7)
            except ue.HTTPError as err:
                result = err
            with result:
                status = result.code
                if status in (401, 403):
                    raise OnvifDenied(
                        f"{method} denied access (HTTP {status}). "
                        "Check the username, local password and clock."
                    )
                raw = result.read(2_000_000)
            if method == "GetDeviceInformation" and status in (404, 405, 501):
                raise NoOnvif(f"ONVIF service unavailable (HTTP {status}).")
            root = ET.fromstring(raw)
        except ET.ParseError:
            if (
                method == "GetDeviceInformation"
                and status == 200
                and raw.lstrip().lower().startswith((b"<html", b"<!doctype html"))
            ):
                raise NoOnvif("The ONVIF identification endpoint returned HTML.") from None
            raise CameraError(f"{method} returned invalid ONVIF XML (HTTP {status}).")
        except (OSError, ValueError) as err:
            if (
                method == "GetDeviceInformation"
                and isinstance(err, OSError)
                and not isinstance(err, ue.HTTPError)
            ):
                raise NoOnvif("The ONVIF identification service is unreachable.")
            raise CameraError(
                f"{method} connection or authentication failed ({type(err).__name__}). Check the IP and ONVIF port."
            )
        resp = root.find(".//{*}" + method + "Response")
        if resp is None or status != 200:
            raise CameraError(f"No valid response to {method} (HTTP {status}).")
        return resp

    def identify(self, model, firmware, identity):
        self.model, self.firmware, self.identity = model.strip(), firmware.strip(), identity
        self.family = model_family(self.model)
        if (
            not self.family
            or not self.firmware
            or any(not s.isprintable() or len(s) > 128 for s in (self.model, self.firmware))
        ):
            raise CameraError(
                "The camera did not report a valid C1C, H3c or H8c model and firmware. No changes sent."
            )
        detail("Model", self.model)
        detail("Firmware", self.firmware)

    def start(self, sdk, no_onvif=False):
        self.no_onvif = no_onvif
        try:
            info = sdk.device_info()
        except MissingDeviceInfo as exc:
            if self.no_onvif:
                raise MissingDeviceInfo(f"{exc} ONVIF is disabled.") from None
            print(exc, "Checking device information via ONVIF...")
            self.discover()
            detail("Identification", "ONVIF Media2" if self.media == M2 else "ONVIF Media1")
            return
        self.native = True
        self.media = None
        self.profiles = None
        self.identify(*info)
        detail("Identification", "SDK, channel 1")
        detail("ONVIF", "Disabled" if no_onvif else "Available as a fallback")

    def supplementary(self):
        """Query ONVIF at most once to discover missing profiles."""
        if not self.native:
            return self
        if self.no_onvif or self.onvif_checked:
            return self.onvif
        self.onvif_checked = True
        aux = Camera(self.ip, self.port, self.user, self.password)
        print("Checking additional options via ONVIF...")
        try:
            aux.discover()
        except NoOnvif as exc:
            print(exc, "Using only the limits available from the SDK.")
            return None
        if aux.family != self.family or not same_variant(self.model, aux.model):
            raise CameraError("The SDK and ONVIF reported different models. No changes sent.")
        if self.binding:
            validate_streams(aux, *self.binding)
        self.onvif = aux
        return aux

    def native_identity_matches(self, sdk):
        """Recheck the SDK identity only when it was available at login."""
        return not self.native or sdk.device_info() == (self.model, self.firmware, self.identity)

    def unchanged(self, sdk):
        if not self.native_identity_matches(sdk):
            return False
        aux = self.onvif if self.native else self
        if aux is None:
            return True
        return aux.video_profiles(aux.media) == aux.profiles

    def native_streams(self):
        # Use only the selected IP. Keep credentials out of ffprobe arguments.
        account = quote(self.user, safe="") + ":" + quote(self.password, safe="")
        pairs = (
            ("/ch1/main", "/ch1/sub"),
            ("/Streaming/Channels/101", "/Streaming/Channels/102"),
            ("/h264/ch1/main/av_stream", "/h264/ch1/sub/av_stream"),
        )
        for paths in pairs:
            self.uris = [f"rtsp://{account}@{self.ip}:554{path}" for path in paths]
            try:
                main = self.probe(0)
                sub = self.probe(1)
            except RtspDenied:
                raise
            except CameraError:
                continue
            if smaller(sub[1], main[1]):
                stream_table([("Direct RTSP path", *paths), ("RTSP video", video(main), video(sub))])
                return main, sub
        aux = self.supplementary()
        if aux is not None:
            self.uris = aux.uris
            return self.streams()
        raise CameraError(
            "Could not identify two distinct RTSP streams on port 554. Check local RTSP access."
        )

    def discover(self):
        try:
            clock = self.call(DEV, "GetSystemDateAndTime", auth=False).find(".//{*}UTCDateTime")
            if clock is not None:
                parts = [
                    int(val(clock, k))
                    for k in (
                        "Date/Year",
                        "Date/Month",
                        "Date/Day",
                        "Time/Hour",
                        "Time/Minute",
                        "Time/Second",
                    )
                ]
                self.offset = datetime(*parts, tzinfo=timezone.utc).timestamp() - time.time()
        except (ValueError, CameraError):
            pass
        info = self.call(DEV, "GetDeviceInformation")
        serial = val(info, "SerialNumber")
        self.identify(
            val(info, "Model"),
            val(info, "FirmwareVersion"),
            hashlib.sha256(serial.encode()).hexdigest() if serial else None,
        )
        services = self.call(DEV, "GetServices", [("IncludeCapability", "false")])
        for service in services.findall("{*}Service"):
            ns = val(service, "Namespace").rstrip("/")
            if ns in (M1, M2):
                self.endpoint(ns, val(service, "XAddr"))
        for ns in (M2, M1):
            if ns not in self.urls:
                continue
            try:
                self.profiles = self.video_profiles(ns)
                self.media = ns
                self.uris = [self.uri(ns, p[0]) for p in self.profiles]
                if self.uris[0] == self.uris[1]:
                    raise CameraError("Both streams have the same RTSP URI.")
                detail("ONVIF main stream", dimensions(self.profiles[0][1]))
                detail("ONVIF substream", dimensions(self.profiles[1][1]))
                return
            except CameraError as exc:
                print("Media2" if ns == M2 else "Media1", str(exc))
                if isinstance(exc, OnvifDenied):
                    raise
        raise CameraError("Could not distinguish two ONVIF video profiles. No changes sent.")

    def video_profiles(self, ns):
        reply = self.call(ns, "GetProfiles", [("Type", "All")] if ns == M2 else [])
        entries = []
        for p in reply.findall("{*}Profiles"):
            enc = p.find(
                "{*}Configurations/{*}VideoEncoder" if ns == M2 else "{*}VideoEncoderConfiguration"
            )
            if enc is None:
                continue
            width, height = (val(enc, "Resolution/" + k) for k in ("Width", "Height"))
            if (
                not width.isdecimal()
                or not height.isdecimal()
                or not p.get("token")
                or not enc.get("token")
            ):
                raise CameraError("Incomplete ONVIF profile.")
            entries.append(
                (p.get("token"), (int(width), int(height)), enc.get("token"), val(enc, "UseCount", "1"))
            )
        if len(entries) != 2:
            raise CameraError("Unexpected number of video profiles.")
        main, sub = sorted(entries, key=lambda p: p[1][0] * p[1][1], reverse=True)
        if main[0] == sub[0] or main[2] == sub[2] or not smaller(sub[1], main[1]):
            raise CameraError("Cannot identify the two encoders unambiguously.")
        return (main, sub)

    def uri(self, ns, profile):
        if ns == M2:
            stream = ("Protocol", "RTSP")
        else:
            stream = ET.Element(tag(M1, "StreamSetup"))
            add(stream, TT, "Stream", "RTP-Unicast")
            add(add(stream, TT, "Transport"), TT, "Protocol", "RTSP")
        reply = self.call(ns, "GetStreamUri", [stream, ("ProfileToken", profile)])
        x = urlsplit(val(reply, "Uri") or val(reply, "MediaUri/Uri"))
        if x.scheme != "rtsp" or not x.hostname or not x.path:
            raise CameraError("Invalid RTSP URI.")
        account = quote(self.user, safe="") + ":" + quote(self.password, safe="")
        return x._replace(netloc=f"{account}@{self.ip}:{x.port or 554}", fragment="").geturl()

    def ffprobe(self, n, entries, *options, timeout=15):
        # Pass the password via stdin. Never display ffprobe stderr.
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-rtsp_transport",
            "tcp",
            "-select_streams",
            "v:0",
            *options,
            "-show_entries",
            entries,
            "-of",
            "json",
            "-/i",
            "/dev/stdin",
        ]
        env = {k: v for k, v in os.environ.items() if k not in ("FFREPORT", "LD_LIBRARY_PATH")}
        try:
            p = subprocess.run(
                cmd,
                input=self.uris[n].encode(),
                capture_output=True,
                timeout=timeout,
                env=env,
                check=True,
            )
            return json.loads(p.stdout)
        except subprocess.CalledProcessError as err:
            if re.search(rb"(?i)\b(?:401 Unauthorized|403 Forbidden)\b", err.stderr or b""):
                raise RtspDenied("RTSP access denied. Check local access before continuing.") from None
            raise CameraError(f"Could not verify RTSP stream {n + 1}.") from None
        except (
            subprocess.SubprocessError,
            ValueError,
            AttributeError,
            TypeError,
            KeyError,
            IndexError,
            OSError,
        ):
            raise CameraError(
                f"Could not verify RTSP stream {n + 1}. Check ffprobe 7+ and the connection limit."
            ) from None

    def probe(self, n):
        try:
            s = self.ffprobe(n, "stream=codec_name,width,height")["streams"][0]
            codec = {"h264": 1, "hevc": 10}[s["codec_name"].lower()]
            dims = int(s["width"]), int(s["height"])
            if min(dims) <= 0:
                raise ValueError
            return codec, dims
        except (ValueError, AttributeError, TypeError, KeyError, IndexError, OverflowError):
            raise CameraError(f"Invalid video data on RTSP stream {n + 1}.") from None

    def measure_gop(self, flow, block):
        interval = nominal_interval(block)
        seconds = min(45, max(6, math.ceil(2 * interval) + 3)) if interval else 35
        print(f"Sampling about {seconds} s of RTSP video from the {flow.label}...", flush=True)
        try:
            data = self.ffprobe(
                flow,
                "frame=key_frame,best_effort_timestamp_time",
                "-show_frames",
                "-read_intervals",
                f"%+{seconds}",
                timeout=seconds + 15,
            )
            gaps = keyframe_gaps(data["frames"])
        except (CameraError, KeyError, ValueError, TypeError, OverflowError):
            print("Inconclusive measurement. Could not analyze the RTSP frames.")
            return False
        rate = observed_fps(data["frames"])
        heading(f"RTSP sample  |  {flow.label}")
        if rate is not None:
            detail("Average frame rate", f"{rate:.2f} fps")
        if not gaps:
            print("Inconclusive measurement. The sample contains fewer than two keyframes.")
            return False
        detail("Keyframe intervals", len(gaps))
        samples = sorted(set(gaps), key=lambda pair: (pair[0], pair[1] or 0))[:6]
        table(
            [
                (f"{count} frames", f"{duration:g} s" if duration is not None else "Time unavailable")
                for count, duration in samples
            ]
        )
        if interval is not None:
            matched = sum(count == block.wIntervalFrameI for count, _ in gaps)
            detail("GOP matches", f"{matched}/{len(gaps)} intervals ({block.wIntervalFrameI} frames)")
            if matched != len(gaps):
                print(
                    "The sample differs from the nominal GOP. Scene changes or frame loss can affect spacing."
                )
        return True

    def streams(self, *, header=True):
        result = []
        for n in range(2):
            try:
                result.append(self.probe(n))
            except CameraError as exc:
                print(exc)
                result.append(None)
        stream_table([("RTSP video", video(result[0]), video(result[1]))], header=header)
        return tuple(result)


def stream_table(rows, *, header=True):
    """Use the same column boundaries for SDK, RTSP and verification results."""
    if header:
        rows = [("Setting", "Main stream", "Substream"), *rows]
    columns = min(100, shutil.get_terminal_size().columns)
    gap = "  |  " if columns >= 70 else " | " if columns >= 44 else "|"
    available = max(6, columns - 2 - 2 * len(gap))
    label = min(19, available // 3)
    sub = (available - label) // 2
    table(rows, gap=gap, widths=(label, available - label - sub, sub))


def observed_fps(frames):
    """Use video presentation timestamps, including in FULL mode."""
    stamps = []
    for frame in frames:
        try:
            stamp = float(frame["best_effort_timestamp_time"])
        except (TypeError, ValueError, KeyError, OverflowError):
            return None
        if not math.isfinite(stamp) or (stamps and stamp <= stamps[-1]):
            return None
        stamps.append(stamp)
    if len(stamps) < 2 or stamps[-1] - stamps[0] < 1:
        return None
    return (len(stamps) - 1) / (stamps[-1] - stamps[0])


def keyframe_gaps(frames):
    """Count decoded frames between complete pairs of keyframes."""
    previous = None
    result = []
    if not isinstance(frames, list):
        raise ValueError
    for index, frame in enumerate(frames):
        if not isinstance(frame, dict) or frame.get("key_frame") not in (0, 1):
            raise ValueError
        if not frame["key_frame"]:
            continue
        try:
            stamp = float(frame.get("best_effort_timestamp_time"))
        except (TypeError, ValueError, OverflowError):
            stamp = None
        if previous is not None:
            start, first = previous
            dt = stamp - first if stamp is not None and first is not None else 0
            result.append((index - start, round(dt, 3) if math.isfinite(dt) and dt > 0 else None))
        previous = index, stamp
    return result


def video(result):
    if result is None:
        return "unavailable"
    code, (width, height) = result
    return f"{codec_name(code)} {width}x{height}"


def codec_name(code):
    return {H264_PRIVATE: "private H.264", H264: "H.264", H265: "H.265"}.get(code, f"code {code}")


# Linux64 HCNetSDK types in the library's native byte order.
B, W, D, L = C.c_uint8, C.c_uint16, C.c_uint32, C.c_int32
P, S = C.c_void_p, C.c_char_p


class DeviceV40(C.Structure):
    """Read-only fields. The native SDK returns values in host byte order."""

    _fields_ = [
        ("dwSize", D),
        ("sDVRName", B * 32),
        ("dwDVRID", D),
        ("dwRecycleRecord", D),
        ("sSerialNumber", B * 48),
        ("dwSoftwareVersion", D),
        ("dwSoftwareBuildDate", D),
        ("versions", D * 4),
        ("ports", B * 8),
        ("byChanNum", B),
        ("byStartChan", B),
        ("outputs", B * 5),
        ("byIPChanNum", B),
        ("features", B * 6),
        ("wDevType", W),
        ("byDevTypeName", B * 24),
        ("alarm", B * 6),
        ("byHighIPChanNum", B),
        ("byEnableRemotePowerOn", B),
        ("wDevClass", W),
        ("byRes2", B * 6),
    ]


class Stream(C.Structure):
    _fields_ = [
        ("byStreamType", B),
        ("byResolution", B),
        ("byBitrateType", B),
        ("byPicQuality", B),
        ("dwVideoBitrate", D),
        ("dwVideoFrameRate", D),
        ("wIntervalFrameI", W),
        ("byIntervalBPFrame", B),
        ("byres1", B),
        ("byVideoEncType", B),
        ("byAudioEncType", B),
        ("byVideoEncComplexity", B),
        ("byEnableSvc", B),
        ("byFormatType", B),
        ("byAudioBitRate", B),
        ("bySteamSmooth", B),
        ("byAudioSamplingRate", B),
        ("bySmartCodec", B),
        ("byDepthMapEnable", B),
        ("wAverageVideoBitrate", W),
    ]


class Config(C.Structure):
    _fields_ = [
        ("dwSize", D),
        ("struNormHighRecordPara", Stream),
        ("struRes", Stream),
        ("struEventRecordPara", Stream),
        ("struNetPara", Stream),
    ]


SIZE = C.sizeof(Config)


class Flow(IntEnum):
    MAIN = 0
    SUB = 1

    @property
    def label(self):
        return ("main stream", "substream")[self]

    @property
    def key(self):
        return self.name.lower()

    @property
    def backup_key(self):
        # Preserve the original JSON schema across all backup versions.
        return ("principal", "secundario")[self]

    @property
    def attr(self):
        return ("struNormHighRecordPara", "struNetPara")[self]

    @property
    def field(self):
        return getattr(Config, self.attr).offset + Stream.byVideoEncType.offset

    @property
    def res_field(self):
        return getattr(Config, self.attr).offset + Stream.byResolution.offset

    @property
    def rate_field(self):
        return getattr(Config, self.attr).offset + Stream.dwVideoBitrate.offset

    @property
    def fps_field(self):
        return getattr(Config, self.attr).offset + Stream.dwVideoFrameRate.offset

    @property
    def gop_field(self):
        return getattr(Config, self.attr).offset + Stream.wIntervalFrameI.offset

    @property
    def other(self):
        return Flow(1 - self)

    def block(self, cfg):
        return getattr(cfg, self.attr)


def validate_layout():
    if (
        C.sizeof(DeviceV40),
        DeviceV40.byDevTypeName.offset,
        DeviceV40.byChanNum.offset,
        DeviceV40.byHighIPChanNum.offset,
    ) != (180, 140, 124, 170):
        raise CameraError("Incompatible SDK device information layout.")
    if (
        C.sizeof(Stream),
        SIZE,
        Flow.MAIN.field,
        Flow.SUB.field,
        Flow.MAIN.rate_field,
        Flow.SUB.rate_field,
        Flow.MAIN.fps_field,
        Flow.SUB.fps_field,
        Flow.MAIN.gop_field,
        Flow.SUB.gop_field,
        Flow.MAIN.res_field,
        Flow.SUB.res_field,
    ) != (28, 116, 20, 104, 8, 92, 12, 96, 16, 100, 5, 89):
        raise CameraError("Incompatible SDK layout on this architecture.")


def library_name(name):
    return bool(re.fullmatch(r"lib[A-Za-z0-9_+.-]+[.]so(?:[.][0-9]+)*", name))


def copy_libraries(entries, opener, destination):
    """Copy only regular libraries from the user-selected official package."""
    choices = []
    records = {}
    for entry in entries:
        key = PurePosixPath(entry.replace("\\", "/"))
        if key.is_absolute() or ".." in key.parts or not library_name(key.name):
            continue
        if key in records:
            raise CameraError("Duplicate SDK files. Select the extracted lib directory.")
        records[key] = entry
    for key in records:
        if key.name == "libhcnetsdk.so" and (key.parent / "libHCCore.so") in records:
            folder = key.parent
            if any(k.parent == folder / "HCNetSDKCom" for k in records):
                choices.append(folder)
    if len(choices) > 1:
        direct = [p for p in choices if p.name.lower() == "lib"]
        choices = direct or choices
    if len(choices) != 1:
        raise CameraError(
            "Could not identify a single SDK library set. Extract the package and point "
            "--sdk to the directory with libhcnetsdk.so and HCNetSDKCom."
        )
    folder = choices[0]
    (destination / "HCNetSDKCom").mkdir()
    total = 0
    for key, entry in records.items():
        if key.parent not in (folder, folder / "HCNetSDKCom"):
            continue
        # Only extract validated library names. Skip links and unrelated files.
        target = destination / key.relative_to(folder)
        with opener(entry) as src, target.open("xb") as dest:
            while chunk := src.read(1024 * 1024):
                total += len(chunk)
                if total > 400 * 1024 * 1024:
                    raise CameraError("The SDK libraries exceed the expected size.")
                dest.write(chunk)


def unpack(source, dest):
    if source.is_dir():
        files = [
            str(p.relative_to(source))
            for p in source.rglob("lib*.so*")
            if p.is_file() and p.resolve().is_relative_to(source)
        ]
        copy_libraries(files, lambda k: (source / k).open("rb"), dest)
    elif source.is_file() and zipfile.is_zipfile(source):
        with zipfile.ZipFile(source) as arch:
            copy_libraries(
                [
                    i.filename
                    for i in arch.infolist()
                    if not i.is_dir() and (i.external_attr >> 28) != 10
                ],
                arch.open,
                dest,
            )
    elif source.is_file() and tarfile.is_tarfile(source):
        with tarfile.open(source, "r:*") as arch:
            copy_libraries([i.name for i in arch if i.isfile()], arch.extractfile, dest)
    else:
        raise CameraError("Set --sdk to the official Linux64 package (ZIP, TAR or extracted directory).")


class SDK:
    """Native HCNetSDK interface with synchronous local login and one channel."""

    def __init__(self, folder):
        self.uid = -1
        self.attempted = False
        validate_layout()
        try:
            lib = C.CDLL(str(folder / "libhcnetsdk.so"))

            def bind(name, ret, *args):
                func = getattr(lib, "NET_DVR_" + name)
                func.argtypes, func.restype = list(args), ret
                return func

            self.last = bind("GetLastError", D)
            self.initcfg = bind("SetSDKInitCfg", L, D, P)
            self.init = bind("Init", L)
            self.cleanup = bind("Cleanup", L)
            self.connect = bind("SetConnectTime", L, D, D)
            self.login = bind("Login_V30", L, S, W, S, S, P)
            self.logout = bind("Logout", L, L)
            self.getcfg = bind("GetDVRConfig", L, L, D, L, P, D, C.POINTER(D))
            self.getability = bind("GetDeviceAbility", L, L, D, P, D, P, D)
            self.setcfg = bind("SetDVRConfig", L, L, D, L, P, D)
        except (OSError, AttributeError) as exc:
            raise CameraError(f"Could not load HCNetSDK for Linux64. {exc}") from None
        name = os.fsencode(folder) + b"/"
        if len(name) >= 245:
            raise CameraError("The temporary path is too long for the SDK.")
        self.paths = [C.create_string_buffer(name, 384)]
        if not self.initcfg(2, self.paths[0]):
            raise CameraError(f"Could not set the SDK path (code {self.last()}).")
        for suffix in (".3", ".1.1", ".1.0.0", ""):
            paths = [folder / ("lib" + stem + ".so" + suffix) for stem in ("crypto", "ssl")]
            if all(p.is_file() for p in paths):
                for key, path in enumerate(paths, 3):
                    self.paths.append(C.create_string_buffer(os.fsencode(path), 384))
                    if not self.initcfg(key, self.paths[-1]):
                        raise CameraError(f"Could not configure SDK dependencies (code {self.last()}).")
                break
        if not self.init():
            raise CameraError(f"Could not initialize HCNetSDK (code {self.last()}).")

    def open(self, host, password):
        data = C.create_string_buffer(2048)  # NET_DVR_DEVICEINFO_V30 output, never displayed
        self.connect(5000, 1)
        self.uid = self.login(host.encode("ascii"), 8000, b"admin", password.encode(), data)
        if self.uid < 0:
            code = self.last()
            detail = {
                1: "The camera rejected the credentials. Check the IP and local admin password. "
                "To avoid locking the account, verify the credentials before trying again.",
                2: "Access denied.",
                5: "Connection limit reached.",
                7: "Could not connect. Check the IP and access to TCP port 8000.",
                152: "This device has no admin account.",
                153: "Account locked. Wait for it to unlock before trying again.",
            }.get(code, "Check the HCNetSDK error code.")
            raise CameraError(
                f"SDK login as admin at {host}:8000 failed (code {code}). {detail} "
                "No changes sent. No automatic retry."
            )

    def close(self):
        if self.uid >= 0:
            self.logout(self.uid)
        self.cleanup()

    def device_info(self):
        """Identify via NET_DVR_GET_DEVICECFG_V40, ignoring the editable device name."""
        out, count = DeviceV40(), D()
        out.dwSize = C.sizeof(out)
        if not self.getcfg(self.uid, 1100, -1, C.byref(out), C.sizeof(out), C.byref(count)):
            raise MissingDeviceInfo(f"SDK device identification failed (1100, error {self.last()}).")
        if count.value != C.sizeof(out) or out.dwSize != count.value:
            raise MissingDeviceInfo(
                f"Unexpected SDK device information size ({count.value}/{out.dwSize})."
            )
        channels = (out.byChanNum, out.byStartChan, out.byIPChanNum, out.byHighIPChanNum)
        if channels in ((0, 0, 0, 0), (1, 0, 0, 0)):
            raise MissingDeviceInfo("The SDK omitted the video channel number.")
        if channels != (1, 1, 0, 0):
            raise CameraError("Without ONVIF, the SDK must confirm a single video channel numbered 1.")
        serial = bytes(out.sSerialNumber).split(b"\0", 1)[0].strip()
        try:
            model = bytes(out.byDevTypeName).split(b"\0", 1)[0].decode("ascii").strip()
        except UnicodeDecodeError:
            model = ""
        if model.upper() in ("", "IP CAMERA", "IPC", "IPCAMERA", "EZVIZ", "NETWORK CAMERA"):
            raise MissingDeviceInfo("The SDK did not return a specific model.")
        if not model_family(model):
            raise CameraError("The SDK model is outside the C1C, H3c and H8c families. No changes sent.")
        version, build = out.dwSoftwareVersion, out.dwSoftwareBuildDate
        if not serial or version in (0, 0xFFFFFFFF) or build in (0, 0xFFFFFFFF):
            raise MissingDeviceInfo("Incomplete device identity or firmware information from the SDK.")
        # Keep all bits, including nonstandard build dates.
        firmware = f"V{version >> 24}.{(version >> 16) & 255}.{version & 65535} build "
        try:
            date = datetime(2000 + (build >> 16), (build >> 8) & 255, build & 255)
            firmware += date.strftime("%y%m%d")
        except ValueError:
            firmware += f"0x{build:08X}"
        return model, firmware, hashlib.sha256(serial).hexdigest()

    def read(self):
        out, count = Config(), D()
        out.dwSize = SIZE
        if not self.getcfg(self.uid, 1040, 1, C.byref(out), SIZE, C.byref(count)):
            raise CameraError(f"GetDVRConfig 1040 failed (code {self.last()}).")
        if count.value != SIZE or out.dwSize != SIZE:
            raise CameraError(f"Unexpected block size ({count.value}/{out.dwSize}, expected {SIZE}).")
        return bytes(out)

    def abilities(self):
        # Read DEVICE_ENCODE_ALL_ABILITY_V20 for video channel 1.
        request = b"<AudioVideoCompressInfo><VideoChannelNumber>1</VideoChannelNumber></AudioVideoCompressInfo>"
        inp = C.create_string_buffer(request)
        out = C.create_string_buffer(1024 * 1024)
        if not self.getability(self.uid, 8, inp, len(request), out, C.sizeof(out)):
            raise CameraError(f"GetDeviceAbility failed for video (code {self.last()}).")
        return parse_caps(out.value)

    def send(self, before, after, flow, target):
        """Never repeat a SET, even after a timeout."""
        if self.attempted or self.uid < 0:
            raise CameraError("Duplicate operation or missing session.")
        check_change(before, after, flow, target)
        payload = Config.from_buffer_copy(after)
        self.attempted = True
        ok = self.setcfg(self.uid, 1041, 1, C.byref(payload), SIZE)
        return None if ok else int(self.last())


# Encoder values and supported settings


class Resolution(NamedTuple):
    index: int
    expected: tuple[int, int]  # RTSP size may differ from the SDK label on restore.


def dimensions(size):
    return f"{size[0]}x{size[1]}"


class Bitrate(NamedTuple):
    """Raw SDK DWORD. A bitrate index can have the same value as a codec."""

    raw: int

    @property
    def value(self):
        return kbps(self.raw)


def read_rate(raw, flow):
    return Bitrate(D.from_buffer_copy(raw, flow.rate_field).value)


class Timing(NamedTuple):
    """Raw SDK codes. None leaves the field exactly as read."""

    fps: int | None = None
    gop: int | None = None

    def fields(self):
        return tuple(
            (name, value)
            for name, value in (("dwVideoFrameRate", self.fps), ("wIntervalFrameI", self.gop))
            if value is not None
        )

    def differences(self, block):
        return Timing(
            self.fps if self.fps != block.dwVideoFrameRate else None,
            self.gop if self.gop != block.wIntervalFrameI else None,
        )

    def names(self):
        return [name for name, value in self._asdict().items() if value is not None]

    def valid(self):
        return (
            bool(self.fields())
            and (self.fps is None or self.fps == AUTO_FPS or 0 <= self.fps < len(FPS))
            and (self.gop is None or self.gop == AUTO_GOP or 1 <= self.gop <= 0xFFFD)
        )

    def confirmation(self):
        values = []
        if self.fps is not None:
            values.append(fps_label(self.fps))
        if self.gop is not None:
            values.append(gop_label(self.gop))
        return "/".join(values)


def check_change(before, after, flow, target):
    validate_layout()
    if (
        not isinstance(flow, Flow)
        or len(before) != SIZE
        or len(after) != SIZE
        or Config.from_buffer_copy(before).dwSize != SIZE
        or before[flow.field] not in READ_CODECS
    ):
        raise CameraError("Invalid configuration block or stream.")
    expected = bytearray(before)
    if isinstance(target, Resolution):
        valid = 0 <= target.index < 254 and target.index != before[flow.res_field]
        if valid:
            expected[flow.res_field] = target.index
    elif isinstance(target, Timing):
        valid = target.valid()
        old = flow.block(Config.from_buffer_copy(before))
        valid = valid and target.differences(old) == target
        if valid:
            if target.fps is not None:
                D.from_buffer(expected, flow.fps_field).value = target.fps
            if target.gop is not None:
                W.from_buffer(expected, flow.gop_field).value = target.gop
    elif isinstance(target, Bitrate):
        old_rate = read_rate(before, flow)
        valid = (
            target.value is not None and old_rate.value is not None and old_rate.value != target.value
        )
        if valid:
            D.from_buffer(expected, flow.rate_field).value = target.raw
    else:
        valid = target in CODECS and before[flow.field] in CODECS and before[flow.field] != target
        if valid:
            expected[flow.field] = target
    if not valid or after != expected:
        raise CameraError("Change blocked. Only the requested fields on the selected stream may change.")


AUTO_FPS, AUTO_GOP = 0xFFFFFFFE, 0xFFFE


def fps_label(code):
    if code == 0:
        return "FULL"
    if code == AUTO_FPS:
        return "AUTO"
    return str(FPS[code]) if 0 < code < len(FPS) else f"unknown (SDK code {code})"


def gop_label(value):
    return "AUTO" if value == AUTO_GOP else str(value)


def nominal_interval(block):
    fps = block.dwVideoFrameRate
    if 0 < fps < len(FPS) and 1 <= block.wIntervalFrameI < AUTO_GOP:
        return block.wIntervalFrameI / FPS[fps]
    return None


FPS = (
    None,
    1 / 16,
    1 / 8,
    1 / 4,
    1 / 2,
    1,
    2,
    4,
    6,
    8,
    10,
    12,
    16,
    20,
    15,
    18,
    22,
    25,
    30,
    35,
    40,
    45,
    50,
    55,
    60,
    3,
    5,
    7,
    9,
    100,
    120,
    24,
    48,
    8.3,
)
KBPS = (
    None,
    None,
    32,
    48,
    64,
    80,
    96,
    128,
    160,
    192,
    224,
    256,
    320,
    384,
    448,
    512,
    640,
    768,
    896,
    1024,
    1280,
    1536,
    1792,
    2048,
    3072,
    4096,
    8192,
    16384,
)


def smaller(sub, main):
    return 0 < sub[0] < main[0] and 0 < sub[1] < main[1]


def parse_caps(data):
    try:
        # Some versions declare GB2312. Only XML names and numbers are used.
        xml = data.split(b"\x00", 1)[0].strip()
        if not xml or b"<!DOCTYPE" in xml.upper():
            raise CameraError("Missing or unexpected capabilities XML.")
        doc = ET.fromstring(xml.decode("utf-8-sig", errors="replace"))
    except (ET.ParseError, ValueError, LookupError):
        raise CameraError("Could not read SDK video capabilities.")
    entries = doc.findall(".//{*}VideoCompressInfo/{*}ChannelList/{*}ChannelEntry")
    channels = [item for item in entries if val(item, "ChannelNumber") == "1"]
    if len(channels) != 1:
        raise CameraError("Channel 1 is missing or ambiguous in the video capabilities.")
    channel = channels[0]
    main = channel.findall("{*}MainChannel")
    sub = channel.findall("{*}SubChannelList/{*}SubChannelEntry")
    if len(main) != 1 or len(sub) != 1:
        raise CameraError("The SDK did not identify exactly one substream on channel 1.")
    result = []
    for item in (main[0], sub[0]):
        ranges = item.findall("{*}VideoEncodeType/{*}Range")
        text = (ranges[0].text or "").strip() if len(ranges) == 1 else ""
        if not re.fullmatch(r"\d{1,3}(?:\s*,\s*\d{1,3})*", text):
            raise CameraError("Missing or ambiguous SDK codec list.")
        supported = frozenset(map(int, text.split(",")))
        choices = {}
        for entry in item.findall("{*}VideoResolutionList/{*}VideoResolutionEntry"):
            idx = val(entry, "Index")
            dims = re.fullmatch(r"(\d+)\s*[xX*]\s*(\d+)", val(entry, "Resolution"))
            if idx.isdecimal() and dims:
                dimension = tuple(map(int, dims.groups()))
                if int(idx) in choices and dimension != choices[int(idx)]:
                    raise CameraError("The SDK lists two sizes for the same resolution index.")
                choices[int(idx)] = dimension
        result.append((supported, choices, sdk_rate_nodes(item), sdk_timing_nodes(item)))
    return tuple(result)


def kbps(v):
    if 0 <= v < len(KBPS):
        return KBPS[v]
    if 0x80000010 <= v < 0xFFFFFFFE:
        return v & 0x7FFFFFFF
    return None


class Limits(NamedTuple):
    minimum: int
    maximum: int
    presets: tuple[int, ...] | None = None

    def accepts(self, value):
        return self.minimum <= value <= self.maximum and (self.presets is None or value in self.presets)

    def __str__(self):
        if self.presets is not None:
            return ", ".join(map(str, self.presets)) + " kbps"
        return f"{self.minimum} to {self.maximum} kbps"


def rate_nodes(parent, key):
    # Keep these fields to compare capabilities before and after confirmation.
    return tuple((val(n, "Min"), val(n, "Max"), val(n, "Range")) for n in parent.findall("{*}" + key))


def parse_limits(nodes):
    """Min and Max are in kbps. Range contains SDK indices."""
    low, high, presets = 16, 0x7FFFFFFD, None
    for a, b, codes in nodes:
        if a or b:
            if not (a.isdecimal() and b.isdecimal() and 0 < int(a) <= int(b)):
                raise CameraError("Invalid bitrate limits.")
            low, high = max(low, int(a)), min(high, int(b))
        if codes:
            if not re.fullmatch(r"\d{1,3}(?:\s*,\s*\d{1,3})*", codes):
                raise CameraError("Invalid bitrate list.")
            values = {kbps(int(c)) for c in codes.split(",")} - {None}
            presets = values if presets is None else presets & values
        if not (a or b or codes):
            raise CameraError("Empty bitrate field.")
    if presets is not None:
        presets = tuple(sorted(k for k in presets if low <= k <= high))
    if not nodes or low > high or presets == ():
        raise CameraError("No compatible bitrate options for the active stream and resolution.")
    return Limits(low, high, presets)


def sdk_rate_nodes(item):
    rates = {}
    for entry in item.findall("{*}VideoResolutionList/{*}VideoResolutionEntry"):
        index = val(entry, "Index")
        if index.isdecimal():
            key = int(index)
            rates[key] = rates.get(key, ()) + rate_nodes(entry, "VideoBitrate")
    return rate_nodes(item, "VideoBitrate"), rates


def encoder_options(camera, flow, block, sizes, effective, ns, profile):
    """Read options bound to the current profile and encoder. No ONVIF writes."""
    token, dims, encoder, _ = profile
    fields = [("ConfigurationToken", encoder), ("ProfileToken", token)]
    name = "H264" if rtsp_codec(block.byVideoEncType) == H264 else "H265"
    allowed_names = {name, "AVC" if name == "H264" else "HEVC"}
    accepted = {dims, effective, sizes[block.byResolution]}
    for params in (fields, fields[:1], fields[1:]):
        try:
            response = camera.call(ns, "GetVideoEncoderConfigurationOptions", params)
        except CameraError as exc:
            if isinstance(exc, OnvifDenied) or params == fields[1:]:
                raise
            continue
        if ns == M2:
            options = [
                opt
                for opt in response.findall("{*}Options")
                if val(opt, "Encoding").upper().replace(".", "") in allowed_names
            ]
        else:
            options = [
                opt
                for prefix in ("{*}Options/", "{*}Options/{*}Extension/")
                for opt in response.findall(prefix + "{*}" + name)
            ]
        matching = []
        for opt in options:
            resolutions = {
                (val(dim, "Width"), val(dim, "Height")) for dim in opt.findall("{*}ResolutionsAvailable")
            }
            if resolutions and not any((str(w), str(h)) in resolutions for w, h in accepted):
                continue
            matching.append(opt)
        if matching:
            yield matching


def onvif_limits(camera, flow, block, sizes, effective):
    name = codec_name(block.byVideoEncType)
    for options in encoder_options(
        camera, flow, block, sizes, effective, camera.media, camera.profiles[flow]
    ):
        nodes = [row for opt in options for row in rate_nodes(opt, "BitrateRange")]
        if nodes:
            return parse_limits(nodes)
    raise CameraError(f"Neither SDK nor ONVIF reported bitrate limits for {name} on the {flow.label}.")


def rate_limits(camera, flow, block, caps, effective):
    _, sizes, (general, specific) = caps[flow][:3]
    nodes = general + specific.get(block.byResolution, ())
    if nodes:
        return "SDK", parse_limits(nodes)
    camera = camera.supplementary()
    if camera is None:
        raise CameraError("The SDK did not report bitrate limits for the active resolution.")
    return "ONVIF", onvif_limits(camera, flow, block, sizes, effective)


class TimingLimits(NamedTuple):
    fps: tuple | None = None
    gop: tuple | None = None

    def combine(self, other):
        fps = self.fps if other.fps is None else other.fps
        if self.fps is not None and other.fps is not None:
            fps = tuple(sorted(set(self.fps) & set(other.fps)))
        gop = self.gop if other.gop is None else other.gop
        if self.gop is not None and other.gop is not None:
            gop = max(self.gop[0], other.gop[0]), min(self.gop[1], other.gop[1])
        return TimingLimits(fps, gop)

    def display(self):
        fps = ", ".join(map(str, self.fps)) if self.fps else "no confirmed numeric values"
        gop = (
            f"{self.gop[0]} to {self.gop[1]} frames"
            if self.gop and self.gop[0] <= self.gop[1]
            else "no confirmed range"
        )
        detail("FPS options", fps)
        detail("GOP range", gop)

    def validate(self, target, restoring):
        if target.fps is not None:
            if target.fps in (0, AUTO_FPS):
                if not restoring:
                    raise CameraError("Special FPS modes are only available when restoring a backup.")
            elif not self.fps or FPS[target.fps] not in self.fps:
                raise CameraError(
                    f"Support for {fps_label(target.fps)} fps is unconfirmed on this stream."
                )
        if target.gop is not None:
            if target.gop == AUTO_GOP and restoring:
                return
            if not self.gop or not self.gop[0] <= target.gop <= self.gop[1]:
                raise CameraError(f"Support for GOP {target.gop} is unconfirmed on this stream.")


# SDK variants that may return a list of frame rate indices.
# Exclude free text and device identifiers from diagnostics.
SDK_FPS_TAG = re.compile(
    r"VideoFrameRate(?:[_-]?(?:P|N|PAL|NTSC|50HZ|60HZ|[0-9]{1,2}))?", re.I | re.ASCII
)
SDK_GOP_TAGS = {"intervalframei", "iframeinterval", "goplength", "govlength", "gopsize"}
SDK_DIAG_TAGS = SDK_GOP_TAGS | {
    "gop",
    "goprange",
    "goplengthrange",
    "govlengthrange",
    "keyframeinterval",
    "framerate",
    "frameraterange",
    "maxframerate",
    "videoframeratelist",
    "videoframeraterange",
    "frameratessupported",
    "iframeintervalrange",
    "fps",
    "fpsrange",
}


def timing_value(text):
    """Display only short numeric lists. Exclude XML, credentials and free text."""
    value = " ".join(text.split())
    if len(value) <= 192 and re.fullmatch(r"[0-9]{1,5}(?:[ ,;.-]+[0-9]{1,5})*", value):
        return value
    return "unknown format" if value else "empty"


def sdk_timing_nodes(root):
    def nodes(item):
        rates, intervals, diagnostic = [], [], []
        gop_metadata = False
        gop_read_only = False
        for child in item:
            name = child.tag.split("}")[-1]
            fps_tag = bool(SDK_FPS_TAG.fullmatch(name))
            if re.search(r"gop|govlength|iframeinterval|keyframeinterval|intervalframei", name, re.I):
                gop_metadata = True
            if name.lower() == "readonlyability":
                restrictions = " ".join([*child.attrib.values(), *child.itertext()])
                if re.search(
                    r"gop|govlength|iframeinterval|keyframeinterval|intervalframei", restrictions, re.I
                ):
                    gop_metadata = gop_read_only = True
            if not fps_tag and name.lower() not in SDK_DIAG_TAGS:
                continue
            fields = {}
            for k, v in list(child.attrib.items()) + [(e.tag, e.text or "") for e in child]:
                key = k.split("}")[-1].lower()
                if key in ("range", "min", "max", "opt", "options", "step"):
                    fields.setdefault(key, []).append(v.strip())
            text = (child.text or "").strip()
            details = [timing_value(text)] if text else []
            for k, values in sorted(fields.items()):
                details.extend(k + "=" + timing_value(v) for v in values[:2])
            diagnostic.append(name + "(" + (", ".join(details) or "no numeric data") + ")")
            if any(len(v) > 1 for v in fields.values()):
                # Ambiguous options cannot authorize a change to this field.
                if fps_tag:
                    rates.append((name, ""))
                elif name.lower() in SDK_GOP_TAGS:
                    intervals.append(("", ""))
                continue
            if fps_tag:
                if "range" in fields:
                    rates.append((name, fields["range"][0]))
                elif not len(child) and not fields and "," in text:
                    # Some revisions store CSV text directly in VideoFrameRate.
                    rates.append((name + " (CSV)", text))
            elif name.lower() in SDK_GOP_TAGS and ("min" in fields or "max" in fields):
                intervals.append((fields.get("min", [""])[0], fields.get("max", [""])[0]))
        return tuple(rates), tuple(intervals), tuple(diagnostic[:12]), gop_metadata, gop_read_only

    return (
        nodes(root),
        tuple(
            (int(val(e, "Index")), nodes(e))
            for e in root.findall("{*}VideoResolutionList/{*}VideoResolutionEntry")
            if val(e, "Index").isdecimal()
        ),
    )


def active_timing_nodes(caps, flow, block):
    if len(caps[flow]) < 4:
        return
    general, entries = caps[flow][3]
    yield "stream", general
    for index, fields in entries:
        if index == block.byResolution:
            yield f"index {index}", fields


def show_timing_nodes(caps, flow, block):
    rows = [
        (location, ", ".join(fields[2]))
        for location, fields in active_timing_nodes(caps, flow, block)
        if len(fields) > 2 and fields[2]
    ]
    note("SDK FPS/GOP diagnostics")
    if rows:
        table(rows)
    else:
        print("    No recognized fields for this stream and resolution.")


def int_range(pair):
    if len(pair) != 2 or not all(re.fullmatch(r"[0-9]{1,9}", s) for s in pair):
        raise CameraError("Invalid numeric FPS or GOP range.")
    lo, hi = map(int, pair)
    if hi < lo or hi < 1:
        raise CameraError("Inconsistent FPS or GOP range.")
    return max(1, lo), hi


def sdk_timing(caps, flow, block, has_onvif_rates):
    result = TimingLimits()
    for _, fields in active_timing_nodes(caps, flow, block):
        rates, intervals = fields[:2]
        sets = []
        for tag_name, text in rates:
            text = text.rstrip(",").rstrip()
            if not re.fullmatch(r"\d{1,3}(?:\s*,\s*\d{1,3})*", text):
                raise CameraError("Invalid SDK frame rate list.")
            codes = set(map(int, text.split(",")))
            # Skip plain CSV lists that could also represent literal frame rates.
            # Keep this independent of the active FPS so restoration is possible.
            if tag_name.endswith(" (CSV)") and (max(codes) >= len(FPS) or not codes.difference(FPS[1:])):
                continue
            sets.append({FPS[c] for c in codes if 0 < c < len(FPS)})
        if sets:
            # ONVIF filters by active profile. Otherwise accept only common values.
            allowed = set.union(*sets) if has_onvif_rates else set.intersection(*sets)
            result = result.combine(TimingLimits(fps=tuple(sorted(allowed))))
        for interval in intervals:
            result = result.combine(TimingLimits(gop=int_range(interval)))
    return result


def onvif_timing(options):
    result = TimingLimits()
    for opt in options:
        rates = opt.get("FrameRatesSupported") or val(opt, "FrameRatesSupported")
        if rates:
            try:
                supported = {float(value) for value in rates.split()}
            except ValueError:
                raise CameraError("Invalid ONVIF frame rate list.") from None
            result = result.combine(TimingLimits(fps=tuple(sorted(set(FPS[1:]) & supported))))
        for r in opt.findall("{*}FrameRateRange"):
            lo, hi = int_range((val(r, "Min"), val(r, "Max")))
            result = result.combine(TimingLimits(fps=tuple(sorted(v for v in FPS[1:] if lo <= v <= hi))))
        if opt.get("GovLengthRange"):
            result = result.combine(TimingLimits(gop=int_range(opt.get("GovLengthRange").split())))
        for r in opt.findall("{*}GovLengthRange"):
            pair = (val(r, "Min"), val(r, "Max")) if len(r) else (r.text or "").split()
            result = result.combine(TimingLimits(gop=int_range(pair)))
    return result


def timing_limits(camera, flow, block, caps, effective, needed=None, requested_fps=None):
    primary = sdk_timing(caps, flow, block, False)
    if camera.no_onvif:
        return primary
    # Only call ONVIF for limits relevant to the requested change.
    keys = needed or ("fps", "gop")
    variants = sdk_timing(caps, flow, block, True)
    regional = "fps" in keys and primary.fps != variants.fps
    if regional and requested_fps is not None:
        # A value present in both lists is already confirmed by the SDK.
        regional = (
            0 < requested_fps < len(FPS)
            and FPS[requested_fps] not in primary.fps
            and FPS[requested_fps] in variants.fps
        )
    if not regional and all(getattr(primary, k) is not None for k in keys):
        return primary
    extra = camera.supplementary()
    if extra is None:
        return primary
    camera = extra
    sizes = caps[flow][1]
    result = TimingLimits()
    for ns in dict.fromkeys((camera.media, M2, M1)):
        if ns not in camera.urls:
            continue
        profile = camera.profiles[flow]
        try:
            if ns != camera.media:
                other = camera.video_profiles(ns)[flow]
                if (other[0], other[2]) != (profile[0], profile[2]) or other[1] not in (
                    sizes[block.byResolution],
                    effective,
                ):
                    continue
                profile = other
            options = next(encoder_options(camera, flow, block, sizes, effective, ns, profile), None)
        except CameraError as exc:
            if isinstance(exc, OnvifDenied):
                raise
            continue
        if options:
            limits = onvif_timing(options)
            # Only use the second service to fill gaps in the first.
            result = TimingLimits(
                result.fps if result.fps is not None else limits.fps,
                result.gop if result.gop is not None else limits.gop,
            )
        if result.fps is not None and result.gop is not None:
            break
    # If the PAL and NTSC lists differ, use the active ONVIF profile
    # to select values also advertised by the SDK.
    if regional and result.fps is not None:
        primary = variants.combine(TimingLimits(fps=result.fps))
    # Use ONVIF limits only where the SDK left gaps.
    return TimingLimits(
        primary.fps if primary.fps is not None else result.fps,
        primary.gop if primary.gop is not None else result.gop,
    )


def before_timing(block, keys):
    return Timing(
        block.dwVideoFrameRate if "fps" in keys else None,
        block.wIntervalFrameI if "gop" in keys else None,
    )


def experimental_gop_available(camera, flow, block, caps, options):
    # Unrecognized GOP metadata also blocks experimental mode.
    return (
        camera.native
        and (camera.model.upper(), camera.firmware) in (C1C_GOP_REVISIONS | H_GOP_REVISIONS)
        and options.gop is None
        and 1 <= block.wIntervalFrameI < AUTO_GOP
        and block.bySmartCodec == 0
        and block.byDepthMapEnable != 1
        and not any(fields[3] for _, fields in active_timing_nodes(caps, flow, block))
    )


def native_gop_trial(camera, flow, block, caps, options):
    return (
        camera.no_onvif
        and (camera.model.upper(), camera.firmware) in H_GOP_REVISIONS
        and experimental_gop_available(camera, flow, block, caps, options)
    )


def gop_read_only(caps, flow, block):
    return any(len(fields) > 4 and fields[4] for _, fields in active_timing_nodes(caps, flow, block))


def check_sdk_channel(camera, before, caps):
    """Without RTSP, use only the single-channel blocks identified by the SDK."""
    if not camera.native or not camera.no_onvif or camera.onvif is not None or not camera.identity:
        raise CameraError("--sdk-only requires native device identification and ONVIF disabled.")
    validate_layout()
    if len(before) != SIZE or Config.from_buffer_copy(before).dwSize != SIZE or len(caps) != 2:
        raise CameraError("Inconsistent SDK compression block or capabilities.")
    cfg = Config.from_buffer_copy(before)
    for flow in Flow:
        block = flow.block(cfg)
        formats, sizes = caps[flow][:2]
        if (
            block.byVideoEncType not in READ_CODECS
            or block.byVideoEncType not in formats
            or block.byResolution >= 254
            or block.byResolution not in sizes
            or min(sizes[block.byResolution]) <= 0
        ):
            raise CameraError(
                f"The SDK could not confirm the codec or resolution index on the {flow.label}."
            )


def show_sdk_gop(camera, before, caps):
    cfg = Config.from_buffer_copy(before)
    for flow in Flow:
        block = flow.block(cfg)
        heading(f"{flow.label.capitalize()} options")
        limits = sdk_timing(caps, flow, block, False)
        limits.display()
        if block.bySmartCodec != 0 or block.byDepthMapEnable == 1:
            note("Changes blocked by SmartCodec or depth mode.")
        elif gop_read_only(caps, flow, block):
            note("The SDK marks GOP as read-only.")
        elif native_gop_trial(camera, flow, block, caps, limits):
            note("A GOP trial is available with explicit confirmation. No range was reported.")
        elif limits.gop is None:
            note("No usable GOP range. Standard GOP changes are unavailable.")
        interval = nominal_interval(block)
        if interval is not None:
            detail("I-frame interval", f"{interval:.3g} s (nominal)")


def describe_timing(flow, block, target):
    rows = []
    if target.fps is not None:
        rows.append(("Frame rate", fps_label(block.dwVideoFrameRate), f"{fps_label(target.fps)} fps"))
    if target.gop is not None:
        rows.append(("GOP", gop_label(block.wIntervalFrameI), f"{gop_label(target.gop)} frames"))
    changes(*rows)
    fps = target.fps if target.fps is not None else block.dwVideoFrameRate
    gop = target.gop if target.gop is not None else block.wIntervalFrameI
    if 0 < fps < len(FPS) and 1 <= gop <= 0xFFFD:
        detail("New I-frame interval", f"{gop / FPS[fps]:.3g} s (nominal)")
    show_sdk_fields([f"{flow.attr}.{name}" for name, _ in target.fields()])
    note("All other fields stay unchanged, including codec, resolution, bitrate and audio.")


def show_rates(camera, before, caps, original):
    cfg = Config.from_buffer_copy(before)
    for flow in Flow:
        block = flow.block(cfg)
        heading(f"{flow.label.capitalize()} options")
        report_codec(camera, caps, block, flow)
        interval = nominal_interval(block)
        if interval is not None:
            detail("I-frame interval", f"{interval:.3g} s (nominal)")
        if block.dwVideoFrameRate == 0:
            note(f"FULL mode. To measure FPS and keyframes, use --stream {flow.key} --measure-gop.")
        try:
            source, limits = rate_limits(camera, flow, block, caps, original[flow][1])
            detail("Bitrate", f"{limits} ({source})")
        except CameraError as exc:
            note(f"Bitrate options unavailable. {exc}")
            if isinstance(exc, OnvifDenied):
                break
        if camera.family == "C1C":
            show_timing_nodes(caps, flow, block)
        try:
            limits = timing_limits(camera, flow, block, caps, original[flow][1])
            limits.display()
            if not limits.fps or not limits.gop or limits.gop[0] > limits.gop[1]:
                if camera.family != "C1C":
                    show_timing_nodes(caps, flow, block)
                note("Settings without confirmed limits are preserved by default.")
                if native_gop_trial(camera, flow, block, caps, limits):
                    note("For a GOP-only trial, choose option 5 and confirm the value.")
                if experimental_gop_available(camera, flow, block, caps, limits):
                    note(f"To measure without writing, use --measure-gop --stream {flow.key}")
        except CameraError as exc:
            note(f"FPS and GOP options unavailable. {exc}")
            if isinstance(exc, OnvifDenied):
                break


def encode_rate(value, old, limits, source):
    if not limits.accepts(value):
        raise CameraError(f"The requested {value} kbps is outside the {source} options ({limits}).")
    # Prefer the active representation for a continuous range.
    if value in KBPS and (limits.presets is not None or old.raw < 0x80000000):
        return Bitrate(KBPS.index(value))
    if source == "ONVIF" and old.raw < 0x80000000:
        raise CameraError(
            "The SDK did not confirm custom bitrates. Pick a standard value within range, such as 512 or 768 kbps."
        )
    return Bitrate(0x80000000 | value)


def mode_name(block):
    return {0: "VBR", 1: "CBR"}.get(block.byBitrateType, f"SDK mode {block.byBitrateType}")


def describe(raw):
    cfg = Config.from_buffer_copy(raw)
    blocks = [flow.block(cfg) for flow in Flow]
    heading("Encoder settings (SDK)")
    rows = [
        ("Codec", *(codec_name(b.byVideoEncType) for b in blocks)),
        ("Resolution index", *(b.byResolution for b in blocks)),
        ("Frame rate (fps)", *(fps_label(b.dwVideoFrameRate) for b in blocks)),
        ("GOP (frames)", *(gop_label(b.wIntervalFrameI) for b in blocks)),
        ("Bitrate", *(f"{kbps(b.dwVideoBitrate) or '?'} kbps ({mode_name(b)})" for b in blocks)),
        ("SmartCodec", *(b.bySmartCodec for b in blocks)),
    ]
    stream_table(rows)


def has_h_substream_mapping(camera, cfg, sizes, main_dims):
    """Require a tested revision, the observed index pair and a verified main stream."""
    return (
        (camera.model.upper(), camera.firmware) in H_SUBSTREAM_REVISIONS
        and sizes == H_SUB_NOMINAL
        and (cfg.struNormHighRecordPara.byResolution, main_dims)
        in ((27, (1920, 1080)), (19, (1280, 720)))
    )


def known_substream_size(camera, cfg, sizes, effective, main_dims):
    """Allow substream exceptions only after validating the main stream."""
    index = cfg.struNetPara.byResolution
    if index == 1 and has_h_substream_mapping(camera, cfg, sizes, main_dims):
        return effective == H_SUB_RTSP[index]
    if index == 3:
        return (
            sizes.get(index) in ((704, 480), (704, 576))
            and effective in ((768, 432), (704, 396))
            and not any(i != index and size == effective for i, size in sizes.items())
        )
    # The tested E0 advertised just one substream resolution.
    # Index 1 maps to 704x396 only for this exact model and firmware.
    return (
        camera.model.upper() == "CS-C1C-E0-1E2WF-BR"
        and camera.firmware == "V5.3.2 build 250109"
        and (cfg.struNormHighRecordPara.byResolution, main_dims)
        in ((27, (1920, 1080)), (19, (1280, 720)))
        and index == 1
        and sizes == {1: (352, 240)}
        and effective == (704, 396)
    )


def validate_streams(camera, raw, rtsp, caps):
    """Require one channel and two streams with an unambiguous mapping across interfaces."""
    if not model_family(camera.model) or not camera.firmware:
        raise CameraError("Unconfirmed model family or firmware.")
    if len(raw) != SIZE or Config.from_buffer_copy(raw).dwSize != SIZE:
        raise CameraError("Invalid configuration size.")
    if len(rtsp) != 2 or not all(rtsp) or not smaller(rtsp[1][1], rtsp[0][1]):
        raise CameraError("Could not distinguish the two RTSP streams.")
    cfg = Config.from_buffer_copy(raw)
    for flow in Flow:
        block = flow.block(cfg)
        formats, sizes = caps[flow][:2]
        dims = sizes.get(block.byResolution)
        code, effective = rtsp[flow]
        profile = None if camera.native else camera.profiles[flow][1]
        if (
            block.byVideoEncType not in READ_CODECS
            or code != rtsp_codec(block.byVideoEncType)
            or block.byVideoEncType not in formats
        ):
            raise CameraError(f"The SDK and RTSP report different codecs on the {flow.label}.")
        if dims == effective and (camera.native or profile == effective):
            continue
        if not (
            flow == Flow.SUB
            and known_substream_size(camera, cfg, sizes, effective, rtsp[Flow.MAIN][1])
            and (camera.native or profile in (dims, effective))
        ):
            onvif = "" if camera.native else f", ONVIF = {profile}"
            error = UnknownSubstreamSize if flow == Flow.SUB else CameraError
            raise error(
                f"Resolution mismatch on the {flow.label} (SDK index {block.byResolution} = {dims}, RTSP = {effective}{onvif}). No changes sent."
            )
        note(
            f"The substream uses SDK index {block.byResolution} "
            f"({dimensions(dims)} nominal, {dimensions(effective)} over RTSP)."
        )


def h_substream_recovery(camera, raw, caps, streams):
    """Only valid after checking the main stream, codecs and stream order."""
    return (
        camera.native
        and camera.onvif is None
        and bool(camera.identity)
        and (camera.model.upper(), camera.firmware) in H_SUBSTREAM_REVISIONS
        and tuple(urlsplit(uri).path for uri in camera.uris) == ("/ch1/main", "/ch1/sub")
        and raw[Flow.MAIN.res_field] == 27
        and streams[Flow.MAIN] == (H264, (1920, 1080))
        and streams[Flow.SUB][0] == H264
        and raw[Flow.SUB.res_field] == 1
        and caps[Flow.SUB][1] == H_SUB_NOMINAL
    )


def resolution_options(camera, flow, before, caps, streams):
    """Accept only unique sizes that keep the streams distinguishable."""
    active = before[flow.res_field]
    sizes = caps[flow][1]
    other = streams[flow.other][1]
    if (
        flow == Flow.SUB
        and has_h_substream_mapping(camera, Config.from_buffer_copy(before), sizes, other)
        and streams[flow][1] == H_SUB_RTSP.get(active)
    ):
        return {
            nominal: Resolution(index, H_SUB_RTSP[index])
            for index, nominal in sorted(sizes.items())
            if index != active and smaller(H_SUB_RTSP[index], other)
        }
    return {
        size: Resolution(index, size)
        for index, size in sorted(sizes.items())
        if index != active
        and 0 <= index < 254
        and active < 254
        and size != streams[flow][1]
        and list(sizes.values()).count(size) == 1
        and (smaller(other, size) if flow == Flow.MAIN else smaller(size, other))
    }


def resolution_label(nominal, target):
    if nominal == target.expected:
        return dimensions(nominal)
    return (
        f"{dimensions(target.expected)} RTSP (SDK index {target.index}, {dimensions(nominal)} nominal)"
    )


def show_resolutions(camera, flow, before, caps, streams):
    active = before[flow.res_field]
    sizes = caps[flow][1]
    effective = dimensions(streams[flow][1])
    heading(f"{flow.label.capitalize()} resolution")
    detail("Current RTSP size", effective)
    detail("Current SDK index", f"{active} ({dimensions(sizes[active])} nominal)")
    options = resolution_options(camera, flow, before, caps, streams)
    if len(sizes) == 1:
        note("No other resolution index advertised.")
    elif any(size != target.expected for size, target in options.items()):
        for i, (size, target) in enumerate(options.items()):
            detail("Alternative sizes" if i == 0 else "", resolution_label(size, target))
    elif options:
        detail("Alternative sizes", ", ".join(dimensions(size) for size in options) + " (nominal)")
    else:
        note("No unique alternative keeps the substream smaller than the main stream.")
    return options


def check_resolution(camera, flow, before, caps, streams, target):
    """Check the selected stream index and the limits at the target resolution."""
    sizes = caps[flow][1]
    cfg = Config.from_buffer_copy(before)
    block = flow.block(cfg)
    if target.index not in sizes or not 0 <= target.index < 254 or block.byResolution >= 254:
        raise CameraError("Unavailable or reserved SDK resolution index.")
    block.byResolution = target.index
    main, sub = [stream[1] for stream in streams]
    if flow == Flow.MAIN:
        main = target.expected
    else:
        sub = target.expected
    if not smaller(sub, main):
        raise CameraError("The substream must be smaller than the main stream in both width and height.")
    if sizes[target.index] != target.expected and not (
        flow == Flow.SUB and known_substream_size(camera, cfg, sizes, sub, main)
    ):
        raise CameraError("The backup resolution does not match the target index.")
    if flow == Flow.MAIN and caps[1][1][cfg.struNetPara.byResolution] != sub:
        if not known_substream_size(camera, cfg, caps[1][1], sub, main):
            raise CameraError("Could not verify the substream resolution with the new main stream size.")
    general, specific = caps[flow][2]
    nodes = general + specific.get(target.index, ())
    rate = kbps(block.dwVideoBitrate)
    rates = parse_limits(nodes) if nodes else None
    if rates and rate is not None and not rates.accepts(rate):
        raise CameraError("The current bitrate is outside the limits for the requested resolution.")
    limits = sdk_timing(caps, flow, block, False)
    fps, gop = block.dwVideoFrameRate, block.wIntervalFrameI
    if limits.fps is not None and 0 < fps < len(FPS) and FPS[fps] not in limits.fps:
        raise CameraError("The current FPS is unavailable at the requested resolution.")
    if limits.gop and 1 <= gop < AUTO_GOP and not limits.gop[0] <= gop <= limits.gop[1]:
        raise CameraError("The current GOP is outside the limits for the requested resolution.")
    return rates, limits


def report_destination(camera, flow, before, caps, streams, target):
    """Show the advertised limits for the target size before any write."""
    try:
        rates, timing = check_resolution(camera, flow, before, caps, streams, target)
    except CameraError as exc:
        detail(f"SDK index {target.index}", f"Change blocked. {exc}")
        return
    fps = ", ".join(map(str, timing.fps)) if timing.fps else "unconfirmed"
    gop = f"{timing.gop[0]} to {timing.gop[1]}" if timing.gop else "unconfirmed"
    nominal = dimensions(caps[flow][1][target.index])
    detail(f"SDK index {target.index}", f"{nominal} nominal")
    detail("  Bitrate", rates or "unconfirmed")
    detail("  FPS options", fps)
    detail("  GOP range", gop)


def report_codec(camera, caps, block, flow):
    codes = changes_allowed(camera.model, block.byVideoEncType, caps[flow][0])
    fmt = ", ".join(codec_name(i) for i in codes) or "no confirmed alternative"
    detail("Alternative codec", fmt)
    if block.bySmartCodec != 0 or block.byDepthMapEnable == 1:
        note("Changes blocked by SmartCodec or depth mode.")
    if not camera.native and (
        not camera.profiles[flow][3].isdecimal() or int(camera.profiles[flow][3]) > 1
    ):
        note("Changes blocked because the encoder may be shared.")


def proposal(before, flow, target, camera, caps):
    cfg = Config.from_buffer_copy(before)
    block = flow.block(cfg)
    aux = camera.onvif if camera.native else camera
    if aux is not None:
        use_count = aux.profiles[flow][3]
        if not use_count.isdecimal() or int(use_count) > 1:
            raise CameraError("Multiple profiles may share the selected encoder.")
    if block.bySmartCodec != 0 or block.byDepthMapEnable == 1:
        raise CameraError(f"Check SmartCodec and depth mode on the {flow.label}.")
    # Preserve the binary GET response, including unknown frame rate codes.
    if isinstance(target, Resolution):
        if target.index not in caps[flow][1]:
            raise CameraError("This stream does not list the requested resolution index.")
        block.byResolution = target.index
    elif isinstance(target, Timing):
        for name, value in target.fields():
            setattr(block, name, value)
    elif isinstance(target, Bitrate):
        if block.byBitrateType not in (0, 1):
            raise CameraError("The SDK could not identify the bitrate mode as VBR or CBR.")
        block.dwVideoBitrate = target.raw
    else:
        if target not in changes_allowed(camera.model, block.byVideoEncType, caps[flow][0]):
            raise CameraError(
                f"Support for switching the {flow.label} to {codec_name(target)} is unconfirmed on this model."
            )
        block.byVideoEncType = target
    after = bytes(cfg)
    check_change(before, after, flow, target)
    return after


# Backups, restoration and verification


def backup(camera, raw, folder, flow, is_rate=False, timing=None, resolution_before=None):
    record = {
        "versao": 2,
        "modelo": camera.model,
        "firmware": camera.firmware,
        "ip": camera.ip,
        "canal": 1,
        "fluxo": flow.backup_key,
        "config_hex": raw.hex(),
        "id_camera": camera.identity,
    }
    if resolution_before is not None:
        record.update(versao=5, parametro="resolucao", rtsp_antes=resolution_before)
    elif timing:
        record.update(versao=4, parametros=timing.names())
    elif is_rate:
        record.update(versao=3, parametro="bitrate")
    folder.mkdir(mode=0o700, exist_ok=True)
    fd, name = tempfile.mkstemp(
        prefix=f"ezviz-{camera.ip}-{flow.key}-before-", suffix=".json", dir=folder
    )
    with os.fdopen(fd, "w", encoding="utf8") as out:
        json.dump(record, out, indent=2, ensure_ascii=False)
        out.write("\n")
        out.flush()
        os.fsync(out.fileno())
    return Path(name)


def restore_choice(camera, path, before):
    """Restore only the selected fields. Build each SET from the current GET response."""
    try:
        if not path.is_file() or path.stat().st_size > 4096:
            raise CameraError("Backup missing or unexpected file size.")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise TypeError
        old = bytes.fromhex(data["config_hex"])
    except (OSError, ValueError, TypeError, KeyError):
        raise CameraError("Could not read the JSON backup.") from None
    if (
        data.get("modelo") != camera.model
        or data.get("firmware") != camera.firmware
        or data.get("ip") != camera.ip
        or data.get("canal") != 1
        or len(old) != SIZE
        or Config.from_buffer_copy(old).dwSize != SIZE
    ):
        raise CameraError("The backup does not match this camera, firmware, IP or channel.")
    is_rate = data.get("versao") == 3 and data.get("parametro") == "bitrate"
    is_res = data.get("versao") == 5 and data.get("parametro") == "resolucao"
    is_timing = (
        data.get("versao") == 4
        and data.get("parametros") in (["fps"], ["gop"], ["fps", "gop"])
        and "parametro" not in data
    )
    if is_timing or (
        "parametros" not in data
        and (is_res or is_rate or (data.get("versao") == 2 and "parametro" not in data))
    ):
        if data.get("id_camera") != camera.identity:
            raise CameraError("The camera identifier differs from the one in the backup.")
        key = data.get("fluxo")
    elif set(data) == {"modelo", "firmware", "ip", "canal", "config_hex"}:
        # Only the early substream backups omitted the stream key.
        key = "secundario"
    elif (
        set(data) == {"modelo", "firmware", "ip", "canal", "config_hex", "fluxo"}
        and data["fluxo"] == "principal"
    ):
        key = "principal"
    else:
        raise CameraError("Unknown backup format.")
    flow = next((f for f in Flow if f.backup_key == key), None)
    if flow is None or old[flow.field] not in (
        READ_CODECS if is_res or is_rate or is_timing else CODECS
    ):
        raise CameraError("Invalid stream or codec in backup.")
    if is_res:
        dims = data.get("rtsp_antes")
        if (
            not isinstance(dims, list)
            or len(dims) != 2
            or not all(type(v) is int and 0 < v <= 65535 for v in dims)
            or other_changes(before, old, flow, resolution=True)
        ):
            raise CameraError(
                "Invalid resolution backup or other fields have changed. Check with --query."
            )
        print(f"Backup verified. Restore only the {flow.label} resolution.")
        return flow, Resolution(old[flow.res_field], tuple(dims))
    if is_timing:
        target = before_timing(flow.block(Config.from_buffer_copy(old)), data["parametros"])
        if not target.valid() or other_changes(before, old, flow, timing=target):
            raise CameraError("Invalid backup or other settings have changed. Check with --query.")
        print(f"Backup verified. Restore {', '.join(target.names()).upper()} on the {flow.label}.")
        return flow, target
    if is_rate:
        rate = read_rate(old, flow)
        if rate.value is None:
            raise CameraError("Invalid bitrate in backup.")
        if other_changes(before, old, flow, True):
            raise CameraError(
                "Other settings have changed since the backup. Check the camera and use --bitrate directly."
            )
        print(f"Backup verified. Restore only the {flow.label} bitrate.")
        return flow, rate
    noncodec = [
        i for i in range(SIZE) if old[i] != before[i] and i not in (flow.field, flow.other.field)
    ]
    if noncodec:
        raise CameraError(
            "Other settings have changed since the backup. Check the camera and select the codec directly."
        )
    print(f"Backup verified. Restore only the {flow.label} codec.")
    return flow, old[flow.field]


def other_changes(current, expected, flow, is_rate=False, timing=None, resolution=False):
    selected = {flow.rate_field if is_rate else flow.field}
    if resolution:
        selected = {flow.res_field}
    if timing:
        selected = {
            getattr(Config, flow.attr).offset + getattr(Stream, name).offset
            for name, _ in timing.fields()
        }
    changes = []
    if current[:4] != expected[:4]:
        changes.append("dwSize")
    for title, desc in (
        ("main", Config.struNormHighRecordPara),
        ("reserved", Config.struRes),
        ("event", Config.struEventRecordPara),
        ("sub", Config.struNetPara),
    ):
        for name, kind in Stream._fields_:
            pos = desc.offset + getattr(Stream, name).offset
            end = pos + C.sizeof(kind)
            if pos not in selected and current[pos:end] != expected[pos:end]:
                changes.append(f"{title}.{name}")
    return changes


def verify_sdk_gop(sdk, camera, before, after, flow, timing, err):
    """Write once, then only read the channel and device identity."""
    for delay in (3, 6):
        time.sleep(delay)
        try:
            if not camera.native_identity_matches(sdk):
                print("The camera identity changed during verification.")
                break
            current = sdk.read()
        except CameraError as exc:
            print(exc)
            continue
        describe(current)
        if current == after:
            success(f"GOP confirmed by SDK  |  {flow.label}  |  {gop_label(timing.gop)} frames")
            print("All other 114 channel bytes match. The actual video interval was not measured.")
            return 0
        extra = other_changes(current, after, flow, timing=timing)
        if extra:
            warn("The camera changed other SDK fields. Check " + ", ".join(extra))
            break
        if current == before and err is not None:
            print("The SDK still reports the previous GOP.")
    warn("Change unconfirmed. Do not repeat the write. Check with --sdk-only --query.")
    return 5


def verify(sdk, camera, before, after, original, flow, err, is_rate=False, timing=None, resolution=None):
    target = after[flow.field]
    expected = list(original)
    expected[flow] = (
        (original[flow][0], resolution.expected) if resolution else (target, original[flow][1])
    )
    current = streams = None
    for wait in (3, 6):
        time.sleep(wait)
        current = streams = None
        # A resolution change may alter ONVIF profiles. Only the native
        # identity is invariant across SET and each fresh channel read.
        try:
            if not camera.native_identity_matches(sdk):
                print("The camera identity changed during verification.")
                break
        except CameraError:
            print("Could not recheck the camera identity via the SDK.")
            continue
        try:
            current = sdk.read()
            describe(current)
        except CameraError as exc:
            print(exc)
        streams = camera.streams(header=current is None)
        if current is not None:
            extra = other_changes(current, after, flow, is_rate, timing, resolution)
            if extra:
                warn("The camera changed other SDK fields. Check " + ", ".join(extra))
                break
            if current[flow.field] not in (before[flow.field], target):
                print("The SDK returned an unexpected codec for the selected stream.")
                break
        if streams[flow.other] and streams[flow.other] != original[flow.other]:
            warn(f"The RTSP format of the {flow.other.label} changed.")
            break
        if resolution:
            if current == after and streams == tuple(expected):
                success(
                    f"Resolution confirmed by SDK and RTSP  |  {flow.label}  |  {video(streams[flow])}"
                )
                print("The other stream and all remaining SDK fields are unchanged.")
                return 0
            continue
        if streams[flow] and streams[flow][1] != original[flow][1]:
            warn(f"The actual resolution of the {flow.label} changed.")
            break
        if timing:
            if current == after and streams == original:
                success(
                    f"Timing confirmed by SDK  |  {flow.label}  |  {' + '.join(timing.names()).upper()}"
                )
                print("Other SDK fields and both RTSP codecs and resolutions are unchanged.")
                return 0
        elif is_rate:
            # Firmware may replace an index with an equivalent custom DWORD.
            if (
                current is not None
                and read_rate(current, flow).value == read_rate(after, flow).value
                and streams == original
            ):
                success(
                    f"Bitrate confirmed by SDK  |  {flow.label}  |  {read_rate(current, flow).value} kbps"
                )
                print("Other SDK fields and both RTSP codecs and resolutions are unchanged.")
                return 0
        elif current == after and streams == tuple(expected):
            success(f"Codec confirmed by SDK and RTSP  |  {flow.label}  |  {video(streams[flow])}")
            print(
                f"The {flow.other.label} remains at {video(streams[flow.other])}. Other SDK fields are unchanged."
            )
            return 0
    if resolution and current == after:
        if (
            streams[flow]
            and streams[flow.other] == original[flow.other]
            and streams[flow][0] == original[flow][0]
        ):
            detail("Confirmed SDK index", resolution.index)
            detail("Observed RTSP size", dimensions(streams[flow][1]))
            detail("Expected RTSP size", dimensions(resolution.expected))
            print("Other SDK fields, both codecs and the other stream are unchanged.")
        print(
            f"The SDK shows the requested index. RTSP could not confirm {dimensions(resolution.expected)} with the other stream unchanged."
        )
    elif not is_rate and not timing and current == after and streams == original:
        print("The SDK shows the new codec. RTSP still shows the previous codec.")
        print("If this persists, you may need to restart the camera during a maintenance window.")
    elif current == before and streams == original and err is not None:
        print("No change observed after the SDK error.")
    else:
        print("Could not verify the change with all other settings preserved.")
    warn("Change unconfirmed. Do not repeat the write. Check with --query.")
    return 5


# Command-line and interactive input


def parse_flow(value):
    key = value.strip().casefold().replace("á", "a")
    for f in Flow:
        if key in (f.key, f.backup_key, f.label):
            return f
    raise argparse.ArgumentTypeError("use main or sub")


def parse_codec(value):
    code = {"H264": H264, "H.264": H264, "H265": H265, "H.265": H265}.get(value.strip().upper())
    if code is None:
        raise argparse.ArgumentTypeError("use H264 or H265")
    return code


def parse_resolution(value):
    match = re.fullmatch(r"([1-9][0-9]{0,4})[xX×]([1-9][0-9]{0,4})", value.strip())
    if not match:
        raise argparse.ArgumentTypeError("enter WIDTHxHEIGHT, for example 1280x720")
    return tuple(map(int, match.groups()))


def parse_rate(value):
    if not re.fullmatch(r"[0-9]{1,10}", value.strip()) or not 16 <= int(value) <= 0x7FFFFFFD:
        raise argparse.ArgumentTypeError("enter the bitrate in whole kbps, for example 768")
    return int(value)


def parse_fps(value):
    text = value.strip().replace(",", ".")
    if re.fullmatch(r"[0-9]{1,3}(?:[.][0-9]{1,6})?", text):
        for code, fps in enumerate(FPS[1:], 1):
            if Decimal(str(fps)) == Decimal(text):
                return code
    raise argparse.ArgumentTypeError(
        "enter a numeric frame rate supported by the SDK, for example 10 or 15"
    )


def parse_gop(value):
    if not re.fullmatch(r"[0-9]{1,5}", value.strip()) or not 1 <= int(value) <= 0xFFFD:
        raise argparse.ArgumentTypeError("enter a positive whole number of frames, for example 20")
    return int(value)


def choose(prompt, parser, values=()):
    choices = {str(number): value for number, value in enumerate(values, 1)}
    while True:
        answer = input(prompt_text(prompt)).strip()
        if not answer or answer == "0":
            return None
        if answer in choices:
            return choices[answer]
        try:
            return parser(answer)
        except argparse.ArgumentTypeError as exc:
            warn(f"Invalid choice. {exc}.")


def choose_stream(before, original):
    heading("Choose a stream")
    cfg = Config.from_buffer_copy(before)
    rows = []
    for flow in Flow:
        block = flow.block(cfg)
        current = video(original[flow]) if original else codec_name(block.byVideoEncType)
        rows.append(
            (
                flow.label.capitalize(),
                current,
                f"{fps_label(block.dwVideoFrameRate)} fps",
                f"GOP {gop_label(block.wIntervalFrameI)}",
            )
        )
    if shutil.get_terminal_size().columns < 56:
        rows = [(name, f"{current}\n{fps}, {gop}") for name, current, fps, gop in rows]
    table(rows, numbered=True)
    return choose("Stream", parse_flow, tuple(Flow))


def choose_setting(flow, current, before):
    block = flow.block(Config.from_buffer_copy(before))
    heading(f"Choose a setting for the {flow.label} ({video(current)})")
    settings = (
        (H264, "Codec", "H.264"),
        (H265, "Codec", "H.265"),
        ("bitrate", "Bitrate", f"Now {kbps(block.dwVideoBitrate) or '?'} kbps ({mode_name(block)})"),
        ("fps", "Frame rate", f"Now {fps_label(block.dwVideoFrameRate)} fps"),
        ("gop", "GOP", f"Now {gop_label(block.wIntervalFrameI)} frames between I-frames"),
        ("both", "FPS and GOP", "Change both together"),
        ("resolution", "Resolution", f"Now {dimensions(current[1])}"),
    )
    table(
        [(label, value + (" (active)" if key == current[0] else "")) for key, label, value in settings],
        numbered=True,
    )
    return choose("Setting", parse_codec, tuple(key for key, _, _ in settings))


def prepare_video(camera, before, caps, args, restore):
    heading("Video streams")
    original = camera.native_streams() if camera.native else camera.streams()
    codecs, indices = [], []
    for f in Flow:
        formats, choices = caps[f][:2]
        codecs.append(", ".join(codec_name(i) for i in sorted(formats)))
        dims = ", ".join(f"{k}={w}x{h}" for k, (w, h) in sorted(choices.items()))
        indices.append(dims or "unavailable")
    stream_table([("SDK codecs", *codecs), ("Nominal SDK indices", *indices)], header=False)
    try:
        validate_streams(camera, before, original, caps)
    except UnknownSubstreamSize:
        if not h_substream_recovery(camera, before, caps, original):
            raise
        detail("Substream SDK index", "1 (352x240 nominal)")
        detail("Observed RTSP size", dimensions(original[1][1]))
        # restore_choice already matched the identifier, model, firmware, IP,
        # channel and all 115 bytes outside the substream resolution index.
        if not (
            restore
            and isinstance(restore[1], Resolution)
            and restore == (Flow.SUB, Resolution(3, H_SUB_RTSP[3]))
        ):
            print(
                "Unrecognized size. Only index 3 can be restored using the original resolution backup."
            )
            print(
                "Use --restore FILE.json with the original backup. Omit --stream, --resolution and --apply."
            )
            if args.query or (not args.apply and args.stream is None and restore is None):
                print("Partial query. No changes sent.")
                return None
            raise
        print("Substream recovery with a verified backup. Only a return to index 3 will be proposed.")
    camera.binding = (before, original, caps)
    if camera.onvif is not None:
        validate_streams(camera.onvif, *camera.binding)
    for f in Flow:
        alternatives = show_resolutions(camera, f, before, caps, original)
        if args.query:
            for destination in alternatives.values():
                report_destination(camera, f, before, caps, original, destination)
    return original


def select_resolution(camera, flow, before, caps, original, target, size):
    """Resolve menu choices, sizes and saved indices with the same checks."""
    active = before[flow.res_field]
    current = original[flow][1]
    if not isinstance(target, Resolution):
        options = resolution_options(camera, flow, before, caps, original)
        if size is None:
            if not options:
                print(f"No alternative resolution for the {flow.label}. No changes sent.")
                return None
            heading(f"Choose a resolution for the {flow.label}")
            table([(resolution_label(size, alt),) for size, alt in options.items()], numbered=True)
            size = choose("Resolution number or size", parse_resolution, tuple(options))
            if size is None:
                print("Canceled. No changes sent.")
                return None
        if size == current:
            print(f"The {flow.label} already delivers {dimensions(current)} over RTSP. No changes sent.")
            return None
        if size == caps[flow][1][active]:
            raise CameraError(
                f"{dimensions(size)} is the label for active index {active}. RTSP delivers {dimensions(current)}. No changes sent."
            )
        matches = [t for label, t in options.items() if size in (label, t.expected)]
        if len(matches) != 1:
            raise CameraError(
                "The size has no unique alternative index or conflicts with the other stream. No changes sent."
            )
        target = matches[0]
    if target.index == active:
        if current != target.expected:
            raise CameraError(
                "The index is active, but the RTSP size differs from the backup. No changes sent."
            )
        print("Resolution already restored. No changes sent.")
        return None
    check_resolution(camera, flow, before, caps, original, target)
    return target


def choose_timing(keys):
    fps = gop = None
    if "fps" in keys:
        fps = choose("New frame rate (fps)", parse_fps)
        if fps is None:
            return None
    if "gop" in keys:
        gop = choose("New GOP (frames)", parse_gop)
        if gop is None:
            return None
    return Timing(fps, gop)


def describe_proposal(camera, flow, before, caps, original, target):
    """Show the verified proposal before requesting confirmation."""
    heading(f"Proposed change  |  {camera.ip}  |  {flow.label}")
    block = flow.block(Config.from_buffer_copy(before))
    if isinstance(target, Resolution):
        active = block.byResolution
        current = original[flow][1]
        nominal = caps[flow][1][target.index]
        if nominal != target.expected:
            detail("Target", resolution_label(nominal, target))
            note("Confirm using the RTSP size.")
        changes(
            ("Expected RTSP size", dimensions(current), dimensions(target.expected)),
            ("SDK index", active, target.index),
        )
        show_sdk_fields([f"{flow.attr}.byResolution"])
        note(
            f"Keep {codec_name(block.byVideoEncType)}, {fps_label(block.dwVideoFrameRate)} fps, "
            f"{read_rate(before, flow).value or '?'} kbps ({mode_name(block)}) and GOP {gop_label(block.wIntervalFrameI)}."
        )
        note("Firmware may change the size or other settings. Both streams will be checked.")
    elif isinstance(target, Timing):
        if original is None:
            detail("Codec", codec_name(block.byVideoEncType))
            detail("SDK resolution index", block.byResolution)
            note(
                f"Keep {fps_label(block.dwVideoFrameRate)} fps, {read_rate(before, flow).value or '?'} kbps ({mode_name(block)}) and the {flow.other.label} unchanged."
            )
        else:
            detail("Current RTSP format", video(original[flow]))
        describe_timing(flow, block, target)
    elif isinstance(target, Bitrate):
        changes(("Bitrate", read_rate(before, flow).value, f"{target.value} kbps ({mode_name(block)})"))
        if block.byBitrateType == 0:
            note("With VBR, actual bandwidth varies with the scene.")
        note(f"Keep {video(original[flow])}, rate control, quality, FPS, GOP and audio.")
        note(f"Only {flow.attr}.dwVideoBitrate can change in the 116-byte block.")
    else:
        changes(("Codec", codec_name(before[flow.field]), codec_name(target)))
        note(f"Keep {dimensions(original[flow][1])}, FPS, bitrate, GOP, audio and all other settings.")
        note(f"Only {flow.attr}.byVideoEncType changes (1 of 116 bytes on channel 1).")
    if original is not None:
        note(f"Keep the {flow.other.label} at {video(original[flow.other])}.")


def show_restore_command(camera, args, path):
    command = ["python", sys.argv[0], camera.ip, "--sdk", str(args.sdk)]
    if args.sdk_only:
        command.append("--sdk-only")
    elif args.no_onvif:
        command.append("--no-onvif")
    if args.experimental_gop:
        command.append("--experimental-gop")
    print("To restore after verification, run this command from the same directory.", flush=True)
    print(shlex.join([*command, "--restore", str(path)]), flush=True)


def operate(sdk, camera, folder, args):
    """Read and validate the camera, preview one change and write only after confirmation."""
    before = sdk.read()
    describe(before)
    caps = sdk.abilities()
    restore = restore_choice(camera, args.restore, before) if args.restore is not None else None
    if args.sdk_only:
        check_sdk_channel(camera, before, caps)
        heading("SDK only  |  Channel 1 GOP  |  ONVIF, RTSP and ffprobe disabled")
        if restore and (not isinstance(restore[1], Timing) or restore[1].names() != ["gop"]):
            raise CameraError("--sdk-only requires a GOP-only backup.")
        if not args.apply and restore is None and args.stream is None:
            show_sdk_gop(camera, before, caps)
            success("Read-only check complete. No changes sent.")
            return 0
        original = None
    else:
        original = prepare_video(camera, before, caps, args, restore)
        if original is None:
            return 2
        if args.measure_gop:
            block = args.stream.block(Config.from_buffer_copy(before))
            print("Read-only measurement. No changes will be sent.")
            return 0 if camera.measure_gop(args.stream, block) else 4
        if not args.apply and args.restore is None and args.stream is None:
            if args.query:
                show_rates(camera, before, caps, original)
                print("Streams identified. Firmware determines which changes the camera accepts.")
            success("Read-only check complete. No changes sent.")
            return 0
        if (
            args.apply
            and args.no_onvif
            and all(
                item is None for item in (args.codec, args.bitrate, args.fps, args.gop, args.resolution)
            )
        ):
            # Show available settings without another login or an ONVIF request.
            show_rates(camera, before, caps, original)
    flow, target, requested = args.stream, args.codec, args.bitrate
    if restore is not None:
        flow, target = restore
        if args.experimental_gop and (not isinstance(target, Timing) or target.names() != ["gop"]):
            raise CameraError("--experimental-gop requires a GOP-only backup.")
        if isinstance(target, Bitrate):
            requested = target.value
    if flow is None:
        flow = choose_stream(before, original)
    if flow is None:
        print("Canceled. No changes sent.")
        return 0
    if args.fps is not None or args.gop is not None:
        target = Timing(args.fps, args.gop)
    if args.resolution is not None:
        target = "resolution"
    if args.sdk_only and target is None:
        target = "gop"
    if target is None and requested is None:
        target = choose_setting(flow, original[flow], before)
        if target is None:
            print("Canceled. No changes sent.")
            return 0

    timing = None
    trial = False
    resolution = None
    is_rate = requested is not None or target == "bitrate"
    if isinstance(target, Resolution) or target == "resolution":
        resolution = select_resolution(camera, flow, before, caps, original, target, args.resolution)
        if resolution is None:
            return 0
        target = resolution
        answer = dimensions(resolution.expected).upper()
    elif isinstance(target, Timing) or target in ("fps", "gop", "both"):
        block = flow.block(Config.from_buffer_copy(before))
        keys = (
            target.names()
            if isinstance(target, Timing)
            else (["fps", "gop"] if target == "both" else [target])
        )
        requested_fps = target.fps if isinstance(target, Timing) else None
        effective = None if args.sdk_only else original[flow][1]
        options = timing_limits(camera, flow, block, caps, effective, keys, requested_fps)
        heading(f"{flow.label.capitalize()} timing")
        options.display()
        if "gop" in keys and gop_read_only(caps, flow, block):
            raise CameraError("The SDK marks GOP as read-only on this stream.")
        h_trial = keys == ["gop"] and native_gop_trial(camera, flow, block, caps, options)
        if h_trial:
            detail("Current GOP", f"{block.wIntervalFrameI} frames. The SDK did not report a range.")
        if args.sdk_only and keys != ["gop"]:
            raise CameraError("Only GOP can be changed in this mode.")
        if not isinstance(target, Timing):
            target = choose_timing(keys)
            if target is None:
                print("Canceled. No changes sent.")
                return 0
        answer = target.confirmation()
        timing = target.differences(block)
        if not timing.fields():
            print(f"The {flow.label} already uses these settings. No changes sent.")
            return 0
        if not before_timing(block, timing.names()).valid():
            raise CameraError(
                "Unknown current FPS or GOP. A safe restore of the selected field cannot be guaranteed."
            )
        trial = h_trial or args.experimental_gop
        if trial:
            if options.gop is not None:
                options.validate(timing, args.restore is not None)
                raise CameraError(
                    "GOP limits are available. Remove --experimental-gop to use standard mode."
                )
            if (
                timing.names() != ["gop"]
                or not 1 <= timing.gop < AUTO_GOP
                or not experimental_gop_available(camera, flow, block, caps, options)
            ):
                raise CameraError(
                    "Experimental GOP is unavailable for this camera, firmware or configuration."
                )
            if not h_trial and args.restore is None and timing.gop >= block.wIntervalFrameI:
                raise CameraError(
                    "This trial can only reduce the GOP. Use --restore with the backup to undo it."
                )
            warn("Experimental GOP without a reported range. Firmware may reject or adjust the value.")
            if h_trial:
                print(
                    f"To return to the current value, choose GOP {block.wIntervalFrameI} in the same mode."
                )
            else:
                print("To undo this change, use --restore with the backup and --experimental-gop.")
        else:
            options.validate(timing, args.restore is not None)
        if trial or args.sdk_only:
            answer = f"GOP {gop_label(timing.gop)}"
        target = timing
    elif is_rate:
        old = read_rate(before, flow)
        if old.value is None:
            raise CameraError(
                "The current bitrate is automatic or unknown. It cannot be restored safely."
            )
        if old.value == requested:
            print(f"The {flow.label} is already at {requested} kbps. No changes sent.")
            return 0
        block = flow.block(Config.from_buffer_copy(before))
        source, limits = rate_limits(camera, flow, block, caps, original[flow][1])
        heading(f"{flow.label.capitalize()} bitrate")
        detail("Current bitrate", f"{old.value} kbps ({mode_name(block)})")
        detail(f"{source} options", limits)
        if requested is None:
            requested = choose("New bitrate (kbps)", parse_rate)
            if requested is None or requested == old.value:
                print("No changes sent.")
                return 0
        if isinstance(target, Bitrate):
            if not limits.accepts(requested):
                raise CameraError("The saved bitrate is outside the current limits.")
        else:
            target = encode_rate(requested, old, limits, source)
        answer = str(requested)
    else:
        if rtsp_codec(before[flow.field]) == target:
            print(
                f"The {flow.label} already uses {codec_name(target)} in the SDK and RTSP. No changes sent."
            )
            return 0
        answer = "H264" if target == H264 else "H265"

    if args.sdk_only and (not isinstance(target, Timing) or target.names() != ["gop"]):
        raise CameraError("This operation is outside the scope of GOP-only mode.")
    after = proposal(before, flow, target, camera, caps)
    describe_proposal(camera, flow, before, caps, original, target)
    if not args.apply and args.restore is None:
        success("Preview only. No changes sent. Add --apply to confirm this change.")
        return 0
    warn("Streaming and recording may stop briefly.")
    if input(prompt_text(f"Type {answer} to write once")).strip().upper() != answer:
        print("Canceled. No changes sent.")
        return 0
    heading("Verifying camera state before writing")
    if (
        not camera.unchanged(sdk)
        or (not args.sdk_only and camera.streams() != original)
        or sdk.abilities() != caps
        or (is_rate and rate_limits(camera, flow, block, caps, original[flow][1]) != (source, limits))
        or (
            timing
            and timing_limits(camera, flow, block, caps, effective, keys, requested_fps) != options
        )
        or sdk.read() != before
    ):
        raise CameraError("The camera state changed during confirmation. No changes sent.")
    try:
        path = backup(
            camera, before, folder, flow, is_rate, timing, original[flow][1] if resolution else None
        )
    except OSError:
        raise CameraError("Could not save the backup in backups/. No changes sent.") from None
    print(f"Backup saved to {path}", flush=True)
    if (resolution or trial or args.sdk_only) and args.restore is None:
        show_restore_command(camera, args, path)
    print("Sending one configuration request to channel 1...", flush=True)
    err = sdk.send(before, after, flow, target)
    if err is not None:
        warn(f"SetDVRConfig returned error {err}. Only verification reads will follow.")
    else:
        print("The SDK accepted the request. Waiting for verification...")
    if args.sdk_only:
        return verify_sdk_gop(sdk, camera, before, after, flow, timing, err)
    result = verify(sdk, camera, before, after, original, flow, err, is_rate, timing, resolution)
    if result == 0 and trial:
        print("Configuration verified. The following measurement is read-only.")
        camera.measure_gop(flow, flow.block(Config.from_buffer_copy(after)))
    return result


class HelpFormatter(argparse.RawDescriptionHelpFormatter):
    """Display only English options while accepting the legacy aliases."""

    def __init__(self, prog):
        super().__init__(prog, max_help_position=32)

    def add_argument(self, action):
        if len(action.option_strings) > 1:
            action = copy(action)
            count = 2 if action.option_strings[0] == "-h" else 1
            action.option_strings = action.option_strings[:count]
        super().add_argument(action)


def arguments(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=HelpFormatter,
        allow_abbrev=False,
        add_help=False,
        epilog="""Examples
  %(prog)s --sdk hik.zip --query
  %(prog)s 192.0.2.10 --sdk hik.zip --apply
  %(prog)s --sdk hik.zip --stream sub --gop 12
  %(prog)s --sdk hik.zip --sdk-only --stream sub --gop 12 --apply
  %(prog)s --sdk hik.zip --restore backups/FILE.json

Omit IP to select a camera from .env or enter its IP manually.
Start with --query. To preview a change, use --stream and a setting.
Each confirmed write creates a private JSON backup in ./backups/.""",
    )
    parser.add_argument("-h", "--help", "--ajuda", action="help", help="show this help and exit")
    parser.add_argument(
        "--version", "--versao", action="version", version=TITLE, help="show the version and exit"
    )
    camera = parser.add_argument_group("Camera and connection")
    camera.add_argument(
        "ip",
        nargs="?",
        type=ipaddress.IPv4Address,
        metavar="IP",
        help="camera IPv4 address (skip .env and prompt for the password)",
    )
    camera.add_argument(
        "--sdk",
        type=Path,
        required=True,
        metavar="PATH",
        help="official Linux64 HCNetSDK ZIP, TAR or directory (required)",
    )
    camera.add_argument(
        "--check-password",
        "--conferir-senha",
        action="store_true",
        help="enter the password twice before one login, even with .env",
    )
    camera.add_argument("--no-onvif", "--sem-onvif", action="store_true", help="use SDK and RTSP only")
    camera.add_argument(
        "--sdk-only",
        "--somente-sdk",
        action="store_true",
        help="read settings or change and restore GOP without ONVIF, RTSP or ffprobe",
    )

    actions = parser.add_argument_group("Actions", "Choose one. The default is a basic read-only check.")
    action = actions.add_mutually_exclusive_group()
    action.add_argument(
        "--query",
        "--consultar",
        action="store_true",
        help="inspect both streams and their available settings",
    )
    action.add_argument(
        "--measure-gop",
        "--medir-gop",
        action="store_true",
        help="measure FPS and keyframe spacing over RTSP with --stream",
    )
    action.add_argument(
        "--apply",
        "--aplicar",
        action="store_true",
        help="prompt for missing choices and confirm one change",
    )
    action.add_argument(
        "--restore",
        "--voltar",
        type=Path,
        metavar="FILE.json",
        help="review and restore settings from a matching backup",
    )

    settings = parser.add_argument_group("Stream and settings", "Only --fps and --gop can be combined.")
    settings.add_argument(
        "--stream",
        "--fluxo",
        type=parse_flow,
        metavar="{main,sub}",
        help="select the main stream or substream",
    )
    parameter = settings.add_mutually_exclusive_group()
    parameter.add_argument(
        "--resolution",
        "--resolucao",
        "--resolução",
        type=parse_resolution,
        metavar="WIDTHxHEIGHT",
        help="nominal or mapped RTSP size, e.g. 1280x720",
    )
    parameter.add_argument(
        "--codec",
        type=parse_codec,
        metavar="{H264,H265}",
        help="video codec (also accepts H.264 and H.265)",
    )
    parameter.add_argument(
        "--bitrate",
        type=parse_rate,
        metavar="KBPS",
        help="whole kilobits per second, preserving VBR or CBR",
    )
    settings.add_argument("--fps", type=parse_fps, metavar="FPS", help="frames per second")
    settings.add_argument("--gop", type=parse_gop, metavar="FRAMES", help="I-frame interval in frames")
    settings.add_argument(
        "--experimental-gop",
        "--gop-experimental",
        action="store_true",
        help="GOP trial without a reported range on documented revisions. C1C permits reduction or restore only.",
    )
    args = parser.parse_args(argv)
    timing = args.fps is not None or args.gop is not None
    other = args.codec is not None or args.bitrate is not None or args.resolution is not None
    if args.sdk_only:
        args.no_onvif = True
        if other or args.fps is not None or args.measure_gop:
            parser.error(
                "--sdk-only supports only GOP queries, changes and restores, without RTSP measurement"
            )
    if timing and other:
        parser.error("use --fps and/or --gop separately from --codec, --resolution and --bitrate")
    if (
        args.experimental_gop
        and args.restore is None
        and (args.gop is None or args.fps is not None or args.stream is None)
    ):
        parser.error("--experimental-gop requires --stream with --gop alone, or --restore")
    if args.measure_gop and (args.stream is None or timing or other):
        parser.error("use --measure-gop with --stream and no settings")
    chosen = (args.stream is not None, timing or other)
    if (args.query or args.restore is not None) and any(chosen):
        parser.error("omit --stream and settings when using --query or --restore")
    if not args.apply and not args.measure_gop and any(chosen) and not all(chosen):
        parser.error("for a preview, supply --stream and a setting. For the menu, use --apply")
    if args.restore is not None:
        args.restore = args.restore.expanduser().resolve()
    args.sdk = args.sdk.expanduser().resolve()
    return args


@dataclass(frozen=True)
class CameraProfile:
    ip: str
    name: str = ""
    password: str | None = field(default=None, repr=False)


def parse_profile(fields):
    """Validate each JSON object before duplicate keys can overwrite a credential."""
    values = dict(fields)
    if len(fields) != 3 or set(values) != {"name", "ip", "password"}:
        raise ValueError
    if not all(isinstance(v, str) and v.strip() and v.isprintable() for v in values.values()):
        raise ValueError
    ipaddress.IPv4Address(values["ip"])
    return CameraProfile(**values)


def load_profiles(path):
    """Use the complete camera list or fall back to manual entry without exposing credentials."""
    try:
        if not path.is_file():
            return []
        lines = path.read_text(encoding="utf-8-sig").splitlines()
        text = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
        key, _, value = text.partition("=")
        if key.strip() != "CAMERAS":
            raise ValueError
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == "'":
            value = value[1:-1]
        profiles = json.loads(value, object_pairs_hook=parse_profile)
        if not isinstance(profiles, list) or not all(isinstance(p, CameraProfile) for p in profiles):
            raise ValueError
        return profiles
    except (OSError, ValueError, RecursionError):
        warn("Could not read the CAMERAS list in .env. Enter the camera details manually.")
        return []


def select_camera(ip):
    if ip is not None:
        return CameraProfile(str(ip))
    profiles = load_profiles(ENV_FILE)
    if profiles:
        heading("Choose a camera")
        choices = {str(i): profile for i, profile in enumerate(profiles, 1)}
        table([(profile.name, profile.ip) for profile in profiles], numbered=True, keep_last=True)
        print("  " + menu_key("M", len(profiles)) + "  Enter IP and password manually")
        while True:
            choice = input(prompt_text("Camera")).strip().upper()
            if not choice or choice == "0":
                return None
            if choice == "M":
                break
            if choice in choices:
                return choices[choice]
            warn("Enter a listed number or M for manual entry.")
    try:
        return CameraProfile(str(ipaddress.IPv4Address(input("Camera IPv4 address > ").strip())))
    except ValueError:
        raise CameraError("Invalid IPv4 address.") from None


def local_password(host, confirm):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        password = getpass.getpass(f"Local admin password for {host} (hidden) > ")
        if not password:
            return None
        if "\0" in password:
            raise CameraError("The password contains a null character. No login attempted.")
        if password != password.strip() or not password.isprintable():
            warn("The password contains leading or trailing spaces or nonprinting characters.")
            if input(prompt_text("Type KEEP to use the password exactly as entered")).strip() not in (
                "KEEP",
                "MANTER",
            ):
                return None
        if confirm and password != getpass.getpass("Repeat the local password (hidden) > "):
            raise CameraError("The passwords differ. No login attempted.")
        return password


def main():
    args = arguments()
    if sys.platform != "linux" or platform.machine() not in ("x86_64", "amd64"):
        raise CameraError("This version requires Linux x86-64.")
    if not args.sdk_only and not shutil.which("ffprobe"):
        raise CameraError("Install ffprobe from the ffmpeg package.")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    show_mode(args)
    profile = select_camera(args.ip)
    if profile is None:
        print("Canceled.")
        return 0
    host = profile.ip
    orig_dir = Path.cwd()
    heading("Camera details")
    if profile.name:
        detail("Name", profile.name)
    detail("IP address", host)
    sys.stdout.flush()
    with tempfile.TemporaryDirectory(prefix="ezviz-hc-") as temp:
        folder = Path(temp).resolve()
        unpack(args.sdk, folder)
        os.chdir(folder)
        sdk = None
        try:
            sdk = SDK(folder)
            password = profile.password
            if password is None or args.check_password:
                password = local_password(host, args.check_password)
            if not password:
                print("Canceled.")
                return 0
            camera = Camera(host, 80, "admin", password)
            sdk.open(host, password)
            try:
                camera.start(sdk, args.no_onvif)
            except (MissingDeviceInfo, NoOnvif) as exc:
                if not args.query:
                    raise
                print(exc)
                print("Partial report for channel 1. Cannot verify device identity for changes.")
                describe(sdk.read())
                return 2
            return operate(sdk, camera, orig_dir / "backups", args)
        except BaseException:
            if sdk and sdk.attempted:
                mode = "--sdk-only " if args.sdk_only else ""
                print(f"A write was attempted. Check the camera with {mode}--query before continuing.")
            raise
        finally:
            if sdk:
                sdk.close()
            os.chdir(orig_dir)


if __name__ == "__main__":
    try:
        status = main()
    except (KeyboardInterrupt, EOFError, getpass.GetPassWarning):
        warn("Operation interrupted. Use an interactive terminal.")
        status = 1
    except CameraError as exc:
        print(styled("Error", "1;31"), " | ", wrapped(str(exc), indent=10))
        status = 2
    except Exception as exc:  # noqa: BLE001
        # Never disclose the authenticated URI or the camera response.
        print(styled("Error", "1;31"), " | ", "Local failure or invalid response.", type(exc).__name__)
        status = 3
    sys.exit(status)

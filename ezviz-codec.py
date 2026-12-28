#!/usr/bin/env python3
"""EZVIZ Codec 2.10 | C1C, H3c e H8c | Linux x86-64
Altere resolução, codec, bitrate, FPS ou GOP, mantendo os demais parâmetros de vídeo.
Escolha um fluxo por vez. Sem --aplicar ou --voltar, nenhuma alteração é enviada.
Usa Python 3.10+ e o HCNetSDK da Hikvision. O modo --somente-sdk ajusta apenas GOP.
Os demais modos usam ffprobe 7+ e RTSP. ONVIF é opcional e somente leitura.
A senha local é solicitada pelo terminal. Não são usadas credenciais da nuvem.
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
import urllib.error as ue
import urllib.request as ur
import warnings
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from decimal import Decimal
from enum import IntEnum
from pathlib import Path, PurePosixPath
from typing import NamedTuple
from urllib.parse import quote, urlsplit

# Somente identificadores da família inteira. Não confundir C1C com BC1C ou C1HC.
MODEL_PATTERN = re.compile(
    r"^(?:CS[-_ ])?(?P<family>C1C|H3C|H8C)(?:[-_ (][A-Z0-9._() +/\-]+)?$",
    re.IGNORECASE | re.ASCII,
)
FAMILIES = {"C1C": "C1C", "H3C": "H3c", "H8C": "H8c"}
# A ficha da EZVIZ para estas duas revisões especifica somente H.264.
C1C_D0 = re.compile(r"^(?:CS-)?C1C-D0-1D[12]WFR(?:-BR)?$", re.IGNORECASE | re.ASCII)
# Consultas em campo, sem faixa de GOP anunciada. Não extrapolar para a família.
C1C_GOP_REVISIONS = {
    ("CS-C1C-D0-1D2WFR-BR", "V5.2.8 build 230707"),
    ("CS-C1C-E0-1E2WF-BR", "V5.3.2 build 250109"),
}
# Tamanhos medidos nas duas revisões abaixo. Não generalizar por família.
H_SUB_NOMINAL = {1: (352, 240), 3: (704, 480)}
H_SUB_RTSP = {1: (512, 288), 3: (768, 432)}
H8C_230920 = ("CS-H8C-R100-1K2WKFL-BR", "V5.3.8 build 230920")
H3C_251021 = ("CS-H3C-R100-1K2WFL", "V5.3.8 build 251021")
H_SUBSTREAM_REVISIONS = {H8C_230920, H3C_251021}
# Manter separadas as permissões para GOP sem faixa e os mapas de resolução.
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
    # O código privado só pode ser preservado. Não o usar como alvo de conversão.
    if current == H264_PRIVATE:
        return ()
    return tuple(
        c
        for c in CODECS
        if c in formats and c != current and not (c == H265 and C1C_D0.fullmatch(model))
    )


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


class Falha(Exception):
    pass


class MissingDeviceInfo(Falha):
    """Revisão sem identificação completa via NET_DVR_GET_DEVICECFG_V40."""


class NoOnvif(Falha):
    """Serviço de identificação indisponível, sem erro de autenticação."""


class RtspDenied(Falha):
    pass


class UnknownSubstreamSize(Falha):
    """Tamanho secundário desconhecido, com principal e codecs conferidos."""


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


class SemRedirecionamento(ur.HTTPRedirectHandler):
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
        # A senha e o token WSSE só devem ir ao endereço digitado.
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
            raise Falha("Operação não permitida nesta consulta ONVIF.")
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
        handlers = [ur.ProxyHandler({}), SemRedirecionamento()]
        if auth:
            pw = ur.HTTPPasswordMgrWithDefaultRealm()
            pw.add_password(None, url, self.user, self.password)
            handlers.append(ur.HTTPDigestAuthHandler(pw))
        try:
            opener = ur.build_opener(*handlers)
            try:
                result = opener.open(req, timeout=7)
            except ue.HTTPError as err:
                if err.code in (401, 403):
                    raise Falha(
                        f"{method}: acesso negado (HTTP {err.code}). Confira usuário, senha local e relógio."
                    )
                result = err
            with result:
                raw = result.read(2_000_000)
                status = result.code
            if method == "GetDeviceInformation" and status in (404, 405, 501):
                raise NoOnvif(f"Serviço ONVIF ausente (HTTP {status}).")
            root = ET.fromstring(raw)
        except ET.ParseError:
            if (
                method == "GetDeviceInformation"
                and status == 200
                and raw.lstrip().lower().startswith((b"<html", b"<!doctype html"))
            ):
                raise NoOnvif("O endereço de identificação ONVIF retornou uma página HTML.") from None
            raise Falha(f"{method}: HTTP {status}, resposta sem XML ONVIF válido.")
        except (OSError, ValueError) as err:
            if (
                method == "GetDeviceInformation"
                and isinstance(err, OSError)
                and not isinstance(err, ue.HTTPError)
            ):
                raise NoOnvif("Serviço de identificação ONVIF inacessível.")
            raise Falha(
                f"{method}: erro de conexão ou autenticação ({type(err).__name__}). Confira IP e porta ONVIF."
            )
        resp = root.find(".//{*}" + method + "Response")
        if resp is None or status != 200:
            raise Falha(f"{method} sem resposta válida (HTTP {status}).")
        return resp

    def identify(self, model, firmware, identity):
        self.model, self.firmware, self.identity = model.strip(), firmware.strip(), identity
        self.family = model_family(self.model)
        if (
            not self.family
            or not self.firmware
            or any(not s.isprintable() or len(s) > 128 for s in (self.model, self.firmware))
        ):
            raise Falha(
                "O aparelho não informou modelo C1C, H3c ou H8c e firmware válidos. Nenhuma gravação."
            )
        print(f"Câmera {self.model} | firmware {self.firmware}")

    def start(self, sdk, no_onvif=False):
        self.no_onvif = no_onvif
        try:
            info = sdk.device_info()
        except MissingDeviceInfo as exc:
            if self.no_onvif:
                raise MissingDeviceInfo(f"{exc} O uso do ONVIF foi desativado.") from None
            print(exc, "Consultando a identificação via ONVIF.")
            self.discover()
            print("Identificação ONVIF", "Media2" if self.media == M2 else "Media1")
            return
        self.native = True
        self.media = None
        self.profiles = None
        self.identify(*info)
        print(
            "Identificação SDK | canal 1 | ONVIF desativado."
            if no_onvif
            else "Identificação SDK | canal 1 | ONVIF complementar, se necessário."
        )

    def supplementary(self):
        """Consultar o ONVIF no máximo uma vez para descobrir perfis ausentes."""
        if not self.native:
            return self
        if self.no_onvif or self.onvif_checked:
            return self.onvif
        self.onvif_checked = True
        aux = Camera(self.ip, self.port, self.user, self.password)
        print("Consultando informações complementares pelo ONVIF...")
        try:
            aux.discover()
        except NoOnvif as exc:
            print(exc, "Usando apenas os limites disponíveis no SDK.")
            return None
        if aux.family != self.family or not same_variant(self.model, aux.model):
            raise Falha("Modelos divergentes entre SDK e ONVIF. Nenhuma gravação.")
        if self.binding:
            validate_streams(aux, *self.binding)
        self.onvif = aux
        return aux

    def unchanged(self, sdk):
        if self.native and sdk.device_info() != (self.model, self.firmware, self.identity):
            return False
        aux = self.onvif if self.native else self
        if aux is None:
            return True
        return aux.video_profiles(aux.media) == aux.profiles

    def native_streams(self):
        # Usar exclusivamente o IP digitado. Nenhum segredo é passado nos argumentos do ffprobe.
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
            except Falha:
                continue
            if smaller(sub[1], main[1]):
                print(f"RTSP direto | {paths[0]} | {paths[1]}")
                print("RTSP | principal", video(main), "| secundário", video(sub))
                return main, sub
        aux = self.supplementary()
        if aux is not None:
            self.uris = aux.uris
            return self.streams()
        raise Falha(
            "Não foi possível identificar dois fluxos RTSP distintos na porta 554. Confira o RTSP local."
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
        except (ValueError, Falha):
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
                    raise Falha("Os dois fluxos têm a mesma URI RTSP.")
                for name, (_, dims, _, _) in zip(("principal", "secundário"), self.profiles):
                    print(f"ONVIF {name} | {dims[0]}x{dims[1]}")
                return
            except Falha as exc:
                print("Media2" if ns == M2 else "Media1", str(exc))
                if "acesso negado" in str(exc):
                    raise
        raise Falha("Não foi possível distinguir dois perfis de vídeo ONVIF. Nenhuma gravação.")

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
                raise Falha("Perfil ONVIF incompleto.")
            entries.append(
                (p.get("token"), (int(width), int(height)), enc.get("token"), val(enc, "UseCount", "1"))
            )
        if len(entries) != 2:
            raise Falha("Número inesperado de perfis de vídeo.")
        main, sub = sorted(entries, key=lambda p: p[1][0] * p[1][1], reverse=True)
        if main[0] == sub[0] or main[2] == sub[2] or not smaller(sub[1], main[1]):
            raise Falha("Identificação ambígua dos encoders.")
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
            raise Falha("URI RTSP inválida.")
        account = quote(self.user, safe="") + ":" + quote(self.password, safe="")
        return x._replace(netloc=f"{account}@{self.ip}:{x.port or 554}", fragment="").geturl()

    def ffprobe(self, n, entries, *options, timeout=15):
        # A senha segue pela entrada padrão. Não mostrar a saída de erro do ffprobe.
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
                raise RtspDenied(
                    "Acesso RTSP negado. Verifique o acesso local antes de prosseguir."
                ) from None
            raise Falha(f"RTSP não confirmado para o fluxo {n + 1}.") from None
        except (
            subprocess.SubprocessError,
            ValueError,
            AttributeError,
            TypeError,
            KeyError,
            IndexError,
            OSError,
        ):
            raise Falha(
                f"RTSP não confirmado para o fluxo {n + 1}. Verifique o ffprobe 7+ e o limite de conexões."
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
            raise Falha(f"Dados de vídeo inválidos no fluxo RTSP {n + 1}.") from None

    def measure_gop(self, flow, block):
        interval = nominal_interval(block)
        seconds = min(45, max(6, math.ceil(2 * interval) + 3)) if interval else 35
        print(f"Amostra RTSP do {flow.label} | cerca de {seconds} s de vídeo...", flush=True)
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
        except (Falha, KeyError, ValueError, TypeError, OverflowError):
            print("Medição inconclusiva. Não foi possível analisar os quadros do RTSP.")
            return False
        rate = observed_fps(data["frames"])
        if rate is not None:
            print(f"FPS médio na amostra RTSP do {flow.label} | {rate:.2f} fps")
        if not gaps:
            print("Medição inconclusiva. A amostra contém menos de dois quadros-chave.")
            return False
        print(f"RTSP | {flow.label} | {len(gaps)} intervalo(s) entre quadros-chave na amostra")
        for count, duration in sorted(set(gaps), key=lambda pair: (pair[0], pair[1] or 0))[:6]:
            elapsed = f" | {duration:g} s" if duration is not None else ""
            print(f"  {count} quadros{elapsed}")
        if interval is not None:
            matched = sum(count == block.wIntervalFrameI for count, _ in gaps)
            print(
                f"Intervalos com o GOP configurado ({block.wIntervalFrameI} quadros) | {matched}/{len(gaps)}"
            )
            if matched != len(gaps):
                print(
                    "A amostra difere do GOP nominal. A cena ou perdas de vídeo podem alterar o intervalo."
                )
        return True

    def streams(self):
        result = []
        for n in range(2):
            try:
                result.append(self.probe(n))
            except Falha as exc:
                print(exc)
                result.append(None)
        print("RTSP | principal", video(result[0]), "| secundário", video(result[1]))
        return tuple(result)


def observed_fps(frames):
    """Usar o tempo de apresentação do vídeo, inclusive no modo FULL."""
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
    """Contar quadros decodificados entre pares completos de quadros-chave."""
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
        return "indisponível"
    code, (width, height) = result
    return f"{codec_name(code)} {width}x{height}"


def codec_name(code):
    return {H264_PRIVATE: "H.264 privado", H264: "H.264", H265: "H.265"}.get(code, f"código {code}")


# Tipos do HCNetSDK Linux64. Dados em ordem nativa da biblioteca, não da rede.
B, W, D, L = C.c_uint8, C.c_uint16, C.c_uint32, C.c_int32
P, S = C.c_void_p, C.c_char_p


class DeviceV40(C.Structure):
    """Campos usados apenas para leitura. O SDK nativo entrega valores na ordem do host."""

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
    PRINCIPAL = 0
    SECUNDARIO = 1

    @property
    def label(self):
        return ("principal", "secundário")[self]

    @property
    def key(self):
        return self.name.lower()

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
        raise Falha("Estrutura de identificação do SDK incompatível.")
    if (
        C.sizeof(Stream),
        SIZE,
        Flow.PRINCIPAL.field,
        Flow.SECUNDARIO.field,
        Flow.PRINCIPAL.rate_field,
        Flow.SECUNDARIO.rate_field,
        Flow.PRINCIPAL.fps_field,
        Flow.SECUNDARIO.fps_field,
        Flow.PRINCIPAL.gop_field,
        Flow.SECUNDARIO.gop_field,
        Flow.PRINCIPAL.res_field,
        Flow.SECUNDARIO.res_field,
    ) != (28, 116, 20, 104, 8, 92, 12, 96, 16, 100, 5, 89):
        raise Falha("Estrutura do SDK incompatível nesta arquitetura.")


def library_name(name):
    return bool(re.fullmatch(r"lib[A-Za-z0-9_+.-]+[.]so(?:[.][0-9]+)*", name))


def copy_libraries(entries, opener, destination):
    """Copia apenas bibliotecas regulares de uma distribuição oficial escolhida pelo usuário."""
    choices = []
    records = {}
    for entry in entries:
        key = PurePosixPath(entry.replace("\\", "/"))
        if key.is_absolute() or ".." in key.parts or not library_name(key.name):
            continue
        if key in records:
            raise Falha("SDK com arquivos duplicados. Escolha a pasta lib já extraída.")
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
        raise Falha(
            "Não encontrei um único conjunto de bibliotecas do SDK. Extraia o pacote e use --sdk com a pasta que contém libhcnetsdk.so e HCNetSDKCom."
        )
    folder = choices[0]
    (destination / "HCNetSDKCom").mkdir()
    total = 0
    for key, entry in records.items():
        if key.parent not in (folder, folder / "HCNetSDKCom"):
            continue
        # Nomes validados. Não extrair links ou arquivos não relacionados.
        target = destination / key.relative_to(folder)
        with opener(entry) as src, target.open("xb") as dest:
            while chunk := src.read(1024 * 1024):
                total += len(chunk)
                if total > 400 * 1024 * 1024:
                    raise Falha("Tamanho das bibliotecas acima do esperado.")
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
        raise Falha("Informe em --sdk o pacote oficial Linux64 (ZIP, TAR ou pasta extraída).")


class SDK:
    """API nativa HCNetSDK com login local síncrono e um único canal."""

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
            raise Falha(f"Falha ao carregar o HCNetSDK Linux64. {exc}") from None
        name = os.fsencode(folder) + b"/"
        if len(name) >= 245:
            raise Falha("Caminho temporário muito longo para o SDK.")
        self.paths = [C.create_string_buffer(name, 384)]
        if not self.initcfg(2, self.paths[0]):
            raise Falha(f"Configuração do caminho do SDK falhou. Código {self.last()}.")
        for suffix in (".3", ".1.1", ".1.0.0", ""):
            paths = [folder / ("lib" + stem + ".so" + suffix) for stem in ("crypto", "ssl")]
            if all(p.is_file() for p in paths):
                for key, path in enumerate(paths, 3):
                    self.paths.append(C.create_string_buffer(os.fsencode(path), 384))
                    if not self.initcfg(key, self.paths[-1]):
                        raise Falha(f"Configuração das dependências falhou. Código {self.last()}.")
                break
        if not self.init():
            raise Falha(f"Falha ao iniciar HCNetSDK. Código {self.last()}.")

    def open(self, host, password):
        data = C.create_string_buffer(2048)  # saída NET_DVR_DEVICEINFO_V30, nunca exibida
        self.connect(5000, 1)
        self.uid = self.login(host.encode("ascii"), 8000, b"admin", password.encode(), data)
        if self.uid < 0:
            code = self.last()
            detail = {
                1: "Usuário ou senha recusados. Confira o IP e a senha local de admin desta câmera. "
                "Evite novas tentativas até confirmar a credencial para não bloquear a conta.",
                2: "Acesso não autorizado.",
                5: "Limite de conexões atingido.",
                7: "Sem conexão com a câmera. Verifique o IP e o acesso à porta TCP 8000.",
                152: "Usuário admin inexistente no dispositivo.",
                153: "Conta bloqueada. Aguarde o desbloqueio antes de tentar novamente.",
            }.get(code, "Verifique o código de erro do HCNetSDK.")
            raise Falha(
                f"Login SDK de admin em {host}:8000 falhou. Código {code}. {detail} "
                "Nenhuma gravação. Sem nova tentativa automática."
            )

    def close(self):
        if self.uid >= 0:
            self.logout(self.uid)
        self.cleanup()

    def device_info(self):
        """Identificação por NET_DVR_GET_DEVICECFG_V40, sem confiar no nome editável do aparelho."""
        out, count = DeviceV40(), D()
        out.dwSize = C.sizeof(out)
        if not self.getcfg(self.uid, 1100, -1, C.byref(out), C.sizeof(out), C.byref(count)):
            raise MissingDeviceInfo(
                f"O SDK não confirmou a identificação do aparelho (1100, erro {self.last()})."
            )
        if count.value != C.sizeof(out) or out.dwSize != count.value:
            raise MissingDeviceInfo(
                f"Identificação SDK com tamanho inesperado ({count.value}/{out.dwSize})."
            )
        channels = (out.byChanNum, out.byStartChan, out.byIPChanNum, out.byHighIPChanNum)
        if channels in ((0, 0, 0, 0), (1, 0, 0, 0)):
            raise MissingDeviceInfo("O SDK não informou a numeração do canal de vídeo.")
        if channels != (1, 1, 0, 0):
            raise Falha("Sem ONVIF, o SDK precisa confirmar um único canal de vídeo, de número 1.")
        serial = bytes(out.sSerialNumber).split(b"\0", 1)[0].strip()
        try:
            model = bytes(out.byDevTypeName).split(b"\0", 1)[0].decode("ascii").strip()
        except UnicodeDecodeError:
            model = ""
        if model.upper() in ("", "IP CAMERA", "IPC", "IPCAMERA", "EZVIZ", "NETWORK CAMERA"):
            raise MissingDeviceInfo("O SDK não retornou um modelo específico.")
        if not model_family(model):
            raise Falha("Modelo do SDK fora das famílias C1C, H3c e H8c. Nenhuma gravação.")
        version, build = out.dwSoftwareVersion, out.dwSoftwareBuildDate
        if not serial or version in (0, 0xFFFFFFFF) or build in (0, 0xFFFFFFFF):
            raise MissingDeviceInfo("Identificação ou firmware incompleto no SDK.")
        # Conservar todos os bits, inclusive em versões com data de compilação fora do padrão.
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
            raise Falha(f"GetDVRConfig 1040 falhou. Código {self.last()}.")
        if count.value != SIZE or out.dwSize != SIZE:
            raise Falha(f"Tamanho do bloco inesperado ({count.value}/{out.dwSize}, esperado {SIZE}).")
        return bytes(out)

    def abilities(self):
        # DEVICE_ENCODE_ALL_ABILITY_V20, canal de vídeo 1, sem alteração da câmera.
        request = b"<AudioVideoCompressInfo><VideoChannelNumber>1</VideoChannelNumber></AudioVideoCompressInfo>"
        inp = C.create_string_buffer(request)
        out = C.create_string_buffer(1024 * 1024)
        if not self.getability(self.uid, 8, inp, len(request), out, C.sizeof(out)):
            raise Falha(f"GetDeviceAbility de vídeo falhou. Código {self.last()}.")
        return parse_caps(out.value)

    def send(self, before, after, flow, target):
        """Nunca repetir o SET, inclusive em caso de timeout."""
        if self.attempted or self.uid < 0:
            raise Falha("Operação duplicada ou sem sessão.")
        check_change(before, after, flow, target)
        payload = Config.from_buffer_copy(after)
        self.attempted = True
        ok = self.setcfg(self.uid, 1041, 1, C.byref(payload), SIZE)
        return None if ok else int(self.last())


class Resolution(NamedTuple):
    index: int
    expected: tuple[int, int]  # resposta RTSP esperada, que pode diferir do rótulo ao restaurar


def dimensions(size):
    return f"{size[0]}x{size[1]}"


class Bitrate(NamedTuple):
    """Valor bruto do DWORD do SDK. Um índice de bitrate pode coincidir com um codec."""

    raw: int

    @property
    def value(self):
        return kbps(self.raw)


def read_rate(raw, flow):
    return Bitrate(D.from_buffer_copy(raw, flow.rate_field).value)


class Timing(NamedTuple):
    """Valores brutos do SDK. None mantém o campo exatamente como foi lido."""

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
        raise Falha("Bloco de configuração ou fluxo inválido.")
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
        raise Falha("Alteração bloqueada. Apenas os campos solicitados do fluxo escolhido podem mudar.")


AUTO_FPS, AUTO_GOP = 0xFFFFFFFE, 0xFFFE


def fps_label(code):
    if code == 0:
        return "FULL"
    if code == AUTO_FPS:
        return "AUTO"
    return str(FPS[code]) if 0 < code < len(FPS) else f"desconhecido (código SDK {code})"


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
        # Algumas versões declaram GB2312. Usamos apenas nomes XML e valores numéricos.
        xml = data.split(b"\x00", 1)[0].strip()
        if not xml or b"<!DOCTYPE" in xml.upper():
            raise Falha("XML de capacidades ausente ou inesperado.")
        doc = ET.fromstring(xml.decode("utf-8-sig", errors="replace"))
    except (ET.ParseError, ValueError, LookupError):
        raise Falha("Não foi possível ler as capacidades de vídeo do SDK.")
    entries = doc.findall(".//{*}VideoCompressInfo/{*}ChannelList/{*}ChannelEntry")
    channels = [item for item in entries if val(item, "ChannelNumber") == "1"]
    if len(channels) != 1:
        raise Falha("Canal 1 ausente ou ambíguo na consulta de vídeo.")
    channel = channels[0]
    main = channel.findall("{*}MainChannel")
    sub = channel.findall("{*}SubChannelList/{*}SubChannelEntry")
    if len(main) != 1 or len(sub) != 1:
        raise Falha("O SDK não identificou um único substream para o canal 1.")
    result = []
    for item in (main[0], sub[0]):
        ranges = item.findall("{*}VideoEncodeType/{*}Range")
        text = (ranges[0].text or "").strip() if len(ranges) == 1 else ""
        if not re.fullmatch(r"\d{1,3}(?:\s*,\s*\d{1,3})*", text):
            raise Falha("Lista de codecs do SDK ausente ou ambígua.")
        supported = frozenset(map(int, text.split(",")))
        choices = {}
        for entry in item.findall("{*}VideoResolutionList/{*}VideoResolutionEntry"):
            idx = val(entry, "Index")
            dims = re.fullmatch(r"(\d+)\s*[xX*]\s*(\d+)", val(entry, "Resolution"))
            if idx.isdecimal() and dims:
                dimension = tuple(map(int, dims.groups()))
                if int(idx) in choices and dimension != choices[int(idx)]:
                    raise Falha("Dois tamanhos para a mesma resolução do SDK.")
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
        return f"{self.minimum} a {self.maximum} kbps"


def rate_nodes(parent, key):
    # Guardar os campos para comparar as capacidades antes e depois da confirmação.
    return tuple((val(n, "Min"), val(n, "Max"), val(n, "Range")) for n in parent.findall("{*}" + key))


def parse_limits(nodes):
    """Min/Max estão em kbps. Os números em Range são índices do SDK."""
    low, high, presets = 16, 0x7FFFFFFD, None
    for a, b, codes in nodes:
        if a or b:
            if not (a.isdecimal() and b.isdecimal() and 0 < int(a) <= int(b)):
                raise Falha("Limites de bitrate inválidos.")
            low, high = max(low, int(a)), min(high, int(b))
        if codes:
            if not re.fullmatch(r"\d{1,3}(?:\s*,\s*\d{1,3})*", codes):
                raise Falha("Lista de bitrates inválida.")
            values = {kbps(int(c)) for c in codes.split(",")} - {None}
            presets = values if presets is None else presets & values
        if not (a or b or codes):
            raise Falha("Campo de bitrate vazio.")
    if presets is not None:
        presets = tuple(sorted(k for k in presets if low <= k <= high))
    if not nodes or low > high or presets == ():
        raise Falha("Sem opções de bitrate compatíveis para o fluxo e a resolução atuais.")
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
    """Consulta vinculada ao perfil e ao encoder atuais. Nenhuma escrita ONVIF."""
    token, dims, encoder, _ = profile
    fields = [("ConfigurationToken", encoder), ("ProfileToken", token)]
    name = "H264" if rtsp_codec(block.byVideoEncType) == H264 else "H265"
    allowed_names = {name, "AVC" if name == "H264" else "HEVC"}
    accepted = {dims, effective, sizes[block.byResolution]}
    for params in (fields, fields[:1], fields[1:]):
        try:
            response = camera.call(ns, "GetVideoEncoderConfigurationOptions", params)
        except Falha as exc:
            if "acesso negado" in str(exc) or params == fields[1:]:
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
    raise Falha(f"SDK e ONVIF não informaram limites de bitrate para {name} no fluxo {flow.label}.")


def rate_limits(camera, flow, block, caps, effective):
    _, sizes, (general, specific) = caps[flow][:3]
    nodes = general + specific.get(block.byResolution, ())
    if nodes:
        return "SDK", parse_limits(nodes)
    camera = camera.supplementary()
    if camera is None:
        raise Falha("O SDK não informou limites de bitrate para a resolução ativa.")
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

    def display(self, flow):
        fps = ", ".join(map(str, self.fps)) if self.fps else "sem valores numéricos confirmados"
        gop = (
            f"{self.gop[0]} a {self.gop[1]} quadros"
            if self.gop and self.gop[0] <= self.gop[1]
            else "sem faixa confirmada"
        )
        print(f"Opções do {flow.label} | FPS {fps} | GOP {gop}")

    def validate(self, target, restoring):
        if target.fps is not None:
            if target.fps in (0, AUTO_FPS):
                if not restoring:
                    raise Falha("Modo especial de FPS permitido somente na restauração.")
            elif not self.fps or FPS[target.fps] not in self.fps:
                raise Falha(f"FPS {fps_label(target.fps)} sem suporte confirmado para este fluxo.")
        if target.gop is not None:
            if target.gop == AUTO_GOP and restoring:
                return
            if not self.gop or not self.gop[0] <= target.gop <= self.gop[1]:
                raise Falha(f"GOP {target.gop} sem suporte confirmado para este fluxo.")


# Variantes para as quais o SDK pode retornar uma lista de índices de FPS.
# Excluir nomes livres e dados de identificação do diagnóstico.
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
    """Imprimir só listas numéricas curtas, nunca o XML, credenciais ou campos de texto."""
    value = " ".join(text.split())
    if len(value) <= 192 and re.fullmatch(r"[0-9]{1,5}(?:[ ,;.-]+[0-9]{1,5})*", value):
        return value
    return "formato não reconhecido" if value else "vazio"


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
            diagnostic.append(name + "(" + (", ".join(details) or "sem dados numéricos") + ")")
            if any(len(v) > 1 for v in fields.values()):
                # Um conjunto ambíguo não autoriza nenhuma alteração deste campo.
                if fps_tag:
                    rates.append((name, ""))
                elif name.lower() in SDK_GOP_TAGS:
                    intervals.append(("", ""))
                continue
            if fps_tag:
                if "range" in fields:
                    rates.append((name, fields["range"][0]))
                elif not len(child) and not fields and "," in text:
                    # Algumas revisões usam texto CSV diretamente em VideoFrameRate.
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
    yield "fluxo", general
    for index, fields in entries:
        if index == block.byResolution:
            yield f"índice {index}", fields


def show_timing_nodes(caps, flow, block):
    parts = [
        f"{location} | {', '.join(fields[2])}"
        for location, fields in active_timing_nodes(caps, flow, block)
        if len(fields) > 2 and fields[2]
    ]
    message = " | ".join(parts) or "sem campos de opções reconhecidos para o fluxo e a resolução ativa"
    print(f"Diagnóstico SDK de FPS/GOP do {flow.label} | {message}")


def int_range(pair):
    if len(pair) != 2 or not all(re.fullmatch(r"[0-9]{1,9}", s) for s in pair):
        raise Falha("Faixa numérica de FPS ou GOP inválida.")
    lo, hi = map(int, pair)
    if hi < lo or hi < 1:
        raise Falha("Intervalo de FPS ou GOP inconsistente.")
    return max(1, lo), hi


def sdk_timing(caps, flow, block, has_onvif_rates):
    result = TimingLimits()
    for _, fields in active_timing_nodes(caps, flow, block):
        rates, intervals = fields[:2]
        sets = []
        for tag_name, text in rates:
            text = text.rstrip(",").rstrip()
            if not re.fullmatch(r"\d{1,3}(?:\s*,\s*\d{1,3})*", text):
                raise Falha("Lista de FPS do SDK inválida.")
            codes = set(map(int, text.split(",")))
            # Lista CSV sem Range: ignorar quando também puder representar FPS literais.
            # O critério não depende do FPS em uso, para permitir a restauração.
            if tag_name.endswith(" (CSV)") and (max(codes) >= len(FPS) or not codes.difference(FPS[1:])):
                continue
            sets.append({FPS[c] for c in codes if 0 < c < len(FPS)})
        if sets:
            # ONVIF filtra as variantes pelo perfil em uso. Sem ele, aceitar só valores comuns.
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
                raise Falha("Lista de FPS do ONVIF inválida.") from None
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
    # Evitar chamar ONVIF por um limite que não faz parte da alteração.
    keys = needed or ("fps", "gop")
    variants = sdk_timing(caps, flow, block, True)
    regional = "fps" in keys and primary.fps != variants.fps
    if regional and requested_fps is not None:
        # Um valor presente nas duas listas já foi confirmado no SDK.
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
        except Falha as exc:
            if "acesso negado" in str(exc):
                raise
            continue
        if options:
            limits = onvif_timing(options)
            # O segundo serviço só completa informações ausentes no primeiro.
            result = TimingLimits(
                result.fps if result.fps is not None else limits.fps,
                result.gop if result.gop is not None else limits.gop,
            )
        if result.fps is not None and result.gop is not None:
            break
    # As listas PAL e NTSC do SDK diferem. Desempatar pela lista ONVIF do perfil
    # em uso e manter apenas valores também informados pelo SDK.
    if regional and result.fps is not None:
        primary = variants.combine(TimingLimits(fps=result.fps))
    # Os limites ONVIF completam lacunas. Preservar a lista que o SDK forneceu.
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
    # Uma indicação de GOP não interpretada também impede o modo experimental.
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
    """Sem RTSP, usar somente os blocos identificados pelo SDK no canal único."""
    if not camera.native or not camera.no_onvif or camera.onvif is not None or not camera.identity:
        raise Falha("O modo --somente-sdk exige identificação nativa e ONVIF desativado.")
    validate_layout()
    if len(before) != SIZE or Config.from_buffer_copy(before).dwSize != SIZE or len(caps) != 2:
        raise Falha("Bloco de compressão ou capacidades inconsistentes no SDK.")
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
            raise Falha(f"Codec ou índice de resolução do {flow.label} sem confirmação pelo SDK.")


def show_sdk_gop(camera, before, caps):
    cfg = Config.from_buffer_copy(before)
    for flow in Flow:
        block = flow.block(cfg)
        limits = sdk_timing(caps, flow, block, False)
        limits.display(flow)
        if block.bySmartCodec != 0 or block.byDepthMapEnable == 1:
            print(f"Ajuste do {flow.label} bloqueado por SmartCodec ou modo de profundidade.")
        elif gop_read_only(caps, flow, block):
            print(f"GOP do {flow.label} marcado como somente leitura.")
        elif native_gop_trial(camera, flow, block, caps, limits):
            print(f"GOP do {flow.label} | teste com confirmação explícita, sem faixa anunciada.")
        elif limits.gop is None:
            print(f"GOP do {flow.label} sem faixa utilizável. Ajuste normal indisponível.")
        interval = nominal_interval(block)
        if interval is not None:
            print(f"Intervalo nominal do {flow.label} | {interval:.3g} s entre quadros I")


def describe_timing(flow, block, target):
    if target.fps is not None:
        print(f"FPS | {fps_label(block.dwVideoFrameRate)} → {fps_label(target.fps)}")
    if target.gop is not None:
        print(f"GOP | {gop_label(block.wIntervalFrameI)} → {gop_label(target.gop)} quadros")
    fps = target.fps if target.fps is not None else block.dwVideoFrameRate
    gop = target.gop if target.gop is not None else block.wIntervalFrameI
    if 0 < fps < len(FPS) and 1 <= gop <= 0xFFFD:
        print(f"Intervalo nominal entre quadros I após a troca | {gop / FPS[fps]:.3g} s")
    print("Alterar somente", ", ".join(f"{flow.attr}.{name}" for name, _ in target.fields()))
    print("Manter os demais campos, incluindo codec, resolução, bitrate e áudio.")


def show_rates(camera, before, caps, original):
    cfg = Config.from_buffer_copy(before)
    for flow in Flow:
        block = flow.block(cfg)
        interval = nominal_interval(block)
        if interval is not None:
            print(f"Intervalo nominal do {flow.label} | {interval:.3g} s entre quadros I")
        if block.dwVideoFrameRate == 0:
            print(
                f"Modo FULL no {flow.label} | para medir FPS e quadros-chave, use --fluxo {flow.key} --medir-gop"
            )
        try:
            source, limits = rate_limits(camera, flow, block, caps, original[flow][1])
            print(f"Opções de bitrate do {flow.label} | {source} | {limits}")
        except Falha as exc:
            print(f"Opções de bitrate do {flow.label} indisponíveis. {exc}")
            if "acesso negado" in str(exc):
                break
        if camera.family == "C1C":
            show_timing_nodes(caps, flow, block)
        try:
            limits = timing_limits(camera, flow, block, caps, original[flow][1])
            limits.display(flow)
            if not limits.fps or not limits.gop or limits.gop[0] > limits.gop[1]:
                if camera.family != "C1C":
                    show_timing_nodes(caps, flow, block)
                print(
                    "Os valores atuais não definem a faixa de ajuste. Por padrão, campos sem opções confirmadas serão preservados."
                )
                if native_gop_trial(camera, flow, block, caps, limits):
                    print(
                        "GOP sem faixa | use a opção 5 para um teste isolado com confirmação explícita."
                    )
                if experimental_gop_available(camera, flow, block, caps, limits):
                    print("Para medir sem gravar, use --medir-gop --fluxo", flow.key)
        except Falha as exc:
            print(f"Opções de FPS e GOP do {flow.label} indisponíveis. {exc}")
            if "acesso negado" in str(exc):
                break


def encode_rate(value, old, limits, source):
    if not limits.accepts(value):
        raise Falha(f"Bitrate de {value} kbps fora das opções anunciadas pelo {source} ({limits}).")
    # Preferir a representação atual quando houver uma faixa contínua.
    if value in KBPS and (limits.presets is not None or old.raw < 0x80000000):
        return Bitrate(KBPS.index(value))
    if source == "ONVIF" and old.raw < 0x80000000:
        raise Falha(
            "O SDK não confirmou bitrate personalizado. Escolha um valor padrão, como 512 ou 768 kbps, dentro da faixa."
        )
    return Bitrate(0x80000000 | value)


def mode_name(block):
    return {0: "VBR", 1: "CBR"}.get(block.byBitrateType, f"modo SDK {block.byBitrateType}")


def params(s):
    fps = FPS[s.dwVideoFrameRate] if s.dwVideoFrameRate < len(FPS) else None
    return (
        s.byVideoEncType,
        s.byResolution,
        fps,
        kbps(s.dwVideoBitrate),
        s.wIntervalFrameI,
        s.bySmartCodec,
    )


def describe(raw):
    c = Config.from_buffer_copy(raw)
    for title, s in (("principal", c.struNormHighRecordPara), ("secundário", c.struNetPara)):
        code, res, fps, rate, gop, smart = params(s)
        fps_text = f"{fps_label(s.dwVideoFrameRate)} fps"
        print(
            f"SDK {title} | {codec_name(code)} | resolução nº {res} | {fps_text} | "
            f"{rate or '?'} kbps ({mode_name(s)}) | GOP {gop_label(gop)} | SmartCodec={smart}"
        )


def has_h_substream_mapping(camera, cfg, sizes, main_dims):
    """Exigir a revisão e o par de índices observados, com principal identificado."""
    return (
        (camera.model.upper(), camera.firmware) in H_SUBSTREAM_REVISIONS
        and sizes == H_SUB_NOMINAL
        and (cfg.struNormHighRecordPara.byResolution, main_dims)
        in ((27, (1920, 1080)), (19, (1280, 720)))
    )


def known_substream_size(camera, cfg, sizes, effective, main_dims):
    """Exceções apenas para o fluxo secundário, após a validação do principal."""
    index = cfg.struNetPara.byResolution
    if index == 1 and has_h_substream_mapping(camera, cfg, sizes, main_dims):
        return effective == H_SUB_RTSP[index]
    if index == 3:
        return (
            sizes.get(index) in ((704, 480), (704, 576))
            and effective in ((768, 432), (704, 396))
            and not any(i != index and size == effective for i, size in sizes.items())
        )
    # Relato de campo. A E0 só anunciou uma resolução secundária no SDK.
    # O índice 1 não traduz 704x396 em outras combinações de modelo e firmware.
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
    """Somente um canal, dois fluxos e mapeamento inequívoco nas interfaces disponíveis."""
    if not model_family(camera.model) or not camera.firmware:
        raise Falha("Família ou firmware sem confirmação.")
    if len(raw) != SIZE or Config.from_buffer_copy(raw).dwSize != SIZE:
        raise Falha("Tamanho de configuração inválido.")
    if len(rtsp) != 2 or not all(rtsp) or not smaller(rtsp[1][1], rtsp[0][1]):
        raise Falha("Não foi possível distinguir os dois fluxos RTSP.")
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
            raise Falha(f"Codec inconsistente entre SDK e RTSP no fluxo {flow.label}.")
        if dims == effective and (camera.native or profile == effective):
            continue
        if not (
            flow == Flow.SECUNDARIO
            and known_substream_size(camera, cfg, sizes, effective, rtsp[Flow.PRINCIPAL][1])
            and (camera.native or profile in (dims, effective))
        ):
            onvif = "" if camera.native else f", ONVIF = {profile}"
            error = UnknownSubstreamSize if flow == Flow.SECUNDARIO else Falha
            raise error(
                f"Resolução divergente no fluxo {flow.label} (SDK nº {block.byResolution} = {dims}, RTSP = {effective}{onvif}). Nenhuma gravação."
            )
        print(
            f"Secundário | índice {block.byResolution} do SDK ({dims[0]}x{dims[1]} nominal) e RTSP {effective[0]}x{effective[1]}. Índice mantido."
        )


def h_substream_recovery(camera, raw, caps, streams):
    """Aplicável só após conferir o principal, os codecs e a ordem dos fluxos."""
    return (
        camera.native
        and camera.onvif is None
        and bool(camera.identity)
        and (camera.model.upper(), camera.firmware) in H_SUBSTREAM_REVISIONS
        and tuple(urlsplit(uri).path for uri in camera.uris) == ("/ch1/main", "/ch1/sub")
        and raw[Flow.PRINCIPAL.res_field] == 27
        and streams[Flow.PRINCIPAL] == (H264, (1920, 1080))
        and streams[Flow.SECUNDARIO][0] == H264
        and raw[Flow.SECUNDARIO.res_field] == 1
        and caps[Flow.SECUNDARIO][1] == H_SUB_NOMINAL
    )


def resolution_options(camera, flow, before, caps, streams):
    """Só admitir tamanhos únicos que mantenham os dois fluxos distinguíveis."""
    active = before[flow.res_field]
    sizes = caps[flow][1]
    other = streams[flow.other][1]
    if (
        flow == Flow.SECUNDARIO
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
        and (smaller(other, size) if flow == Flow.PRINCIPAL else smaller(size, other))
    }


def resolution_label(nominal, target):
    if nominal == target.expected:
        return dimensions(nominal)
    return f"{dimensions(target.expected)} RTSP (SDK nº {target.index}, {dimensions(nominal)} nominal)"


def show_resolutions(camera, flow, before, caps, streams):
    active = before[flow.res_field]
    sizes = caps[flow][1]
    effective = dimensions(streams[flow][1])
    print(
        f"Resolução do {flow.label} | RTSP atual {effective} | SDK nº {active} ({dimensions(sizes[active])} nominal)"
    )
    options = resolution_options(camera, flow, before, caps, streams)
    if len(sizes) == 1:
        print(f"  Sem outro índice de resolução anunciado para o {flow.label}.")
    elif any(size != target.expected for size, target in options.items()):
        print(
            "  Alternativas por tamanho | "
            + ", ".join(resolution_label(size, target) for size, target in options.items())
        )
    elif options:
        print("  Alternativas nominais por tamanho | " + ", ".join(dimensions(size) for size in options))
    else:
        print("  Nenhuma alternativa inequívoca mantém o secundário menor que o principal.")
    return options


def check_resolution(camera, flow, before, caps, streams, target):
    """Conferir o índice no fluxo correto e comparar com limites no destino."""
    sizes = caps[flow][1]
    cfg = Config.from_buffer_copy(before)
    block = flow.block(cfg)
    if target.index not in sizes or not 0 <= target.index < 254 or block.byResolution >= 254:
        raise Falha("Índice de resolução indisponível ou reservado no SDK.")
    block.byResolution = target.index
    main, sub = [stream[1] for stream in streams]
    if flow == Flow.PRINCIPAL:
        main = target.expected
    else:
        sub = target.expected
    if not smaller(sub, main):
        raise Falha(
            "O secundário precisa ter largura e altura menores que o principal para identificar os dois fluxos."
        )
    if sizes[target.index] != target.expected and not (
        flow == Flow.SECUNDARIO and known_substream_size(camera, cfg, sizes, sub, main)
    ):
        raise Falha("A resolução do backup não corresponde ao índice de destino.")
    if flow == Flow.PRINCIPAL and caps[1][1][cfg.struNetPara.byResolution] != sub:
        if not known_substream_size(camera, cfg, caps[1][1], sub, main):
            raise Falha("Não foi possível validar a resolução do secundário com o novo principal.")
    general, specific = caps[flow][2]
    nodes = general + specific.get(target.index, ())
    rate = kbps(block.dwVideoBitrate)
    rates = parse_limits(nodes) if nodes else None
    if rates and rate is not None and not rates.accepts(rate):
        raise Falha("O bitrate atual está fora dos limites da resolução solicitada.")
    limits = sdk_timing(caps, flow, block, False)
    fps, gop = block.dwVideoFrameRate, block.wIntervalFrameI
    if limits.fps is not None and 0 < fps < len(FPS) and FPS[fps] not in limits.fps:
        raise Falha("O FPS atual não foi anunciado para a resolução solicitada.")
    if limits.gop and 1 <= gop < AUTO_GOP and not limits.gop[0] <= gop <= limits.gop[1]:
        raise Falha("O GOP atual está fora dos limites da resolução solicitada.")
    return rates, limits


def report_destination(camera, flow, before, caps, streams, target):
    """Mostrar os limites anunciados para o destino antes de qualquer gravação."""
    try:
        rates, timing = check_resolution(camera, flow, before, caps, streams, target)
    except Falha as exc:
        print(f"  SDK nº {target.index} | troca bloqueada | {exc}")
        return
    fps = ", ".join(map(str, timing.fps)) if timing.fps else "sem lista confirmada"
    gop = f"{timing.gop[0]} a {timing.gop[1]}" if timing.gop else "sem faixa confirmada"
    print(
        f"  SDK nº {target.index} ({dimensions(caps[flow][1][target.index])} nominal) | bitrate {rates or 'sem faixa confirmada'} | FPS {fps} | GOP {gop}"
    )


def report_changes(camera, caps, raw):
    cfg = Config.from_buffer_copy(raw)
    for flow in Flow:
        block = flow.block(cfg)
        codes = changes_allowed(camera.model, block.byVideoEncType, caps[flow][0])
        fmt = ", ".join(codec_name(i) for i in codes) or "sem outro codec confirmado"
        print(f"Troca de codec do {flow.label} | {fmt}")
        if block.bySmartCodec != 0 or block.byDepthMapEnable == 1:
            print(f"Fluxo {flow.label} bloqueado por SmartCodec ou modo de profundidade.")
        if not camera.native and (
            not camera.profiles[flow][3].isdecimal() or int(camera.profiles[flow][3]) > 1
        ):
            print(f"Fluxo {flow.label} bloqueado por possível compartilhamento do encoder.")


def proposal(before, flow, target, camera, caps):
    cfg = Config.from_buffer_copy(before)
    block = flow.block(cfg)
    aux = camera.onvif if camera.native else camera
    if aux is not None:
        use_count = aux.profiles[flow][3]
        if not use_count.isdecimal() or int(use_count) > 1:
            raise Falha("O encoder escolhido pode ser compartilhado por vários perfis.")
    if block.bySmartCodec != 0 or block.byDepthMapEnable == 1:
        raise Falha(f"Verifique o SmartCodec e o modo de profundidade do fluxo {flow.label}.")
    # Manter o conteúdo binário do GET, inclusive códigos de FPS desconhecidos.
    if isinstance(target, Resolution):
        if target.index not in caps[flow][1]:
            raise Falha("Índice de resolução ausente neste fluxo.")
        block.byResolution = target.index
    elif isinstance(target, Timing):
        for name, value in target.fields():
            setattr(block, name, value)
    elif isinstance(target, Bitrate):
        if block.byBitrateType not in (0, 1):
            raise Falha("O SDK não identificou o modo de bitrate como VBR ou CBR.")
        block.dwVideoBitrate = target.raw
    else:
        if target not in changes_allowed(camera.model, block.byVideoEncType, caps[flow][0]):
            raise Falha(
                f"Troca para {codec_name(target)} sem suporte confirmado no fluxo {flow.label} deste modelo."
            )
        block.byVideoEncType = target
    after = bytes(cfg)
    check_change(before, after, flow, target)
    return after


def backup(camera, raw, folder, flow, is_rate=False, timing=None, resolution_before=None):
    record = {
        "versao": 2,
        "modelo": camera.model,
        "firmware": camera.firmware,
        "ip": camera.ip,
        "canal": 1,
        "fluxo": flow.key,
        "config_hex": raw.hex(),
        "id_camera": camera.identity,
    }
    if resolution_before is not None:
        record.update(versao=5, parametro="resolucao", rtsp_antes=resolution_before)
    elif timing:
        record.update(versao=4, parametros=timing.names())
    elif is_rate:
        record.update(versao=3, parametro="bitrate")
    fd, name = tempfile.mkstemp(
        prefix=f"ezviz-{camera.ip}-{flow.key}-antes-", suffix=".json", dir=folder
    )
    with os.fdopen(fd, "w", encoding="utf8") as out:
        json.dump(record, out, indent=2, ensure_ascii=False)
        out.write("\n")
        out.flush()
        os.fsync(out.fileno())
    return Path(name)


def restore_choice(camera, path, before):
    """Restaurar apenas os parâmetros selecionados. O SET sempre parte do GET atual."""
    try:
        if not path.is_file() or path.stat().st_size > 4096:
            raise Falha("Backup não encontrado ou de tamanho inesperado.")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise TypeError
        old = bytes.fromhex(data["config_hex"])
    except (OSError, ValueError, TypeError, KeyError):
        raise Falha("Não foi possível ler o backup JSON.") from None
    if (
        data.get("modelo") != camera.model
        or data.get("firmware") != camera.firmware
        or data.get("ip") != camera.ip
        or data.get("canal") != 1
        or len(old) != SIZE
        or Config.from_buffer_copy(old).dwSize != SIZE
    ):
        raise Falha("O backup não corresponde à câmera, firmware, IP ou canal.")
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
            raise Falha("Identificação da câmera diferente da registrada no backup.")
        key = data.get("fluxo")
    elif set(data) == {"modelo", "firmware", "ip", "canal", "config_hex"}:
        # Apenas as versões anteriores de substream omitiram o nome do fluxo.
        key = "secundario"
    elif (
        set(data) == {"modelo", "firmware", "ip", "canal", "config_hex", "fluxo"}
        and data["fluxo"] == "principal"
    ):
        key = "principal"
    else:
        raise Falha("Formato de backup desconhecido.")
    flow = next((f for f in Flow if f.key == key), None)
    if flow is None or old[flow.field] not in (
        READ_CODECS if is_res or is_rate or is_timing else CODECS
    ):
        raise Falha("Fluxo ou codec inválido no backup.")
    if is_res:
        dims = data.get("rtsp_antes")
        if (
            not isinstance(dims, list)
            or len(dims) != 2
            or not all(type(v) is int and 0 < v <= 65535 for v in dims)
            or other_changes(before, old, flow, resolution=True)
        ):
            raise Falha(
                "Backup de resolução inválido ou outros campos alterados. Confira com --consultar."
            )
        print(f"Backup reconhecido. Restaurar apenas a resolução do {flow.label}.")
        return flow, Resolution(old[flow.res_field], tuple(dims))
    if is_timing:
        target = before_timing(flow.block(Config.from_buffer_copy(old)), data["parametros"])
        if not target.valid() or other_changes(before, old, flow, timing=target):
            raise Falha(
                "Backup inválido ou outros parâmetros mudaram desde a cópia. Verifique com --consultar."
            )
        print(
            f"Backup reconhecido. Restaurar {', '.join(target.names()).upper()} do fluxo {flow.label}."
        )
        return flow, target
    if is_rate:
        rate = read_rate(old, flow)
        if rate.value is None:
            raise Falha("Bitrate inválido no backup.")
        if other_changes(before, old, flow, True):
            raise Falha(
                "Outros parâmetros mudaram desde o backup. Consulte a câmera e use --bitrate diretamente."
            )
        print(f"Backup reconhecido. Restaurar somente o bitrate do fluxo {flow.label}.")
        return flow, rate
    noncodec = [
        i for i in range(SIZE) if old[i] != before[i] and i not in (flow.field, flow.other.field)
    ]
    if noncodec:
        raise Falha(
            "Outros parâmetros mudaram desde o backup. Consulte a câmera e escolha o codec diretamente."
        )
    print(f"Backup reconhecido. Restaurar somente o codec do fluxo {flow.label}.")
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
        ("principal", Config.struNormHighRecordPara),
        ("reservado", Config.struRes),
        ("evento", Config.struEventRecordPara),
        ("secundário", Config.struNetPara),
    ):
        for name, kind in Stream._fields_:
            pos = desc.offset + getattr(Stream, name).offset
            end = pos + C.sizeof(kind)
            if pos not in selected and current[pos:end] != expected[pos:end]:
                changes.append(f"{title}.{name}")
    return changes


def verify_sdk_gop(sdk, camera, before, after, flow, timing, err):
    """Uma única gravação, seguida apenas de leituras do canal e da identidade."""
    for delay in (3, 6):
        time.sleep(delay)
        try:
            if not camera.unchanged(sdk):
                print("Identidade da câmera alterada durante a releitura.")
                break
            current = sdk.read()
        except Falha as exc:
            print(exc)
            continue
        describe(current)
        if current == after:
            print(f"GOP confirmado no SDK | {flow.label} | {timing.gop} quadros.")
            print("Outros 114 bytes do canal preservados. O intervalo efetivo do vídeo não foi medido.")
            return 0
        extra = other_changes(current, after, flow, timing=timing)
        if extra:
            print("A câmera alterou outros campos do SDK. Confira", ", ".join(extra))
            break
        if current == before and err is not None:
            print("SDK ainda informa o GOP anterior.")
    print("Ajuste não confirmado. Não repita a gravação. Confira com --somente-sdk --consultar.")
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
        current = None
        try:
            current = sdk.read()
            describe(current)
        except Falha as exc:
            print(exc)
        streams = camera.streams()
        if current is not None:
            extra = other_changes(current, after, flow, is_rate, timing, resolution)
            if extra:
                print("A câmera alterou outros campos do SDK. Confira", ", ".join(extra))
                break
            if current[flow.field] not in (before[flow.field], target):
                print("O SDK retornou um codec inesperado para o fluxo escolhido.")
                break
        if streams[flow.other] and streams[flow.other] != original[flow.other]:
            print(f"Atenção! O RTSP do fluxo {flow.other.label} mudou.")
            break
        if resolution:
            if current == after and streams == tuple(expected):
                print(f"Resolução confirmada no SDK e RTSP | {flow.label} | {video(streams[flow])}")
                print("Outro fluxo e demais campos do SDK preservados.")
                return 0
            continue
        if streams[flow] and streams[flow][1] != original[flow][1]:
            print(f"Atenção! A resolução efetiva do fluxo {flow.label} mudou.")
            break
        if timing:
            if current == after and streams == original:
                print(f"Ajuste confirmado no SDK | {flow.label} | {' e '.join(timing.names()).upper()}")
                print(
                    "Demais campos do SDK preservados. Codecs e resoluções dos dois fluxos RTSP mantidos."
                )
                return 0
        elif is_rate:
            # O firmware pode trocar um índice pelo DWORD personalizado equivalente.
            if (
                current is not None
                and read_rate(current, flow).value == read_rate(after, flow).value
                and streams == original
            ):
                print(
                    f"Bitrate confirmado no SDK | {flow.label} em {read_rate(current, flow).value} kbps"
                )
                print(
                    "Demais campos do SDK preservados. Codecs e resoluções dos dois fluxos RTSP mantidos."
                )
                return 0
        elif current == after and streams == tuple(expected):
            print(f"Troca confirmada no SDK e no RTSP | {flow.label} em {video(streams[flow])}")
            print(
                f"Fluxo {flow.other.label} mantido em {video(streams[flow.other])}. Demais campos do SDK preservados."
            )
            return 0
    if resolution and current == after:
        if (
            streams[flow]
            and streams[flow.other] == original[flow.other]
            and streams[flow][0] == original[flow][0]
        ):
            print(
                f"Índice SDK nº {resolution.index} confirmado | RTSP observado {dimensions(streams[flow][1])} | esperado {dimensions(resolution.expected)}."
            )
            print("Demais campos do SDK, codecs e outro fluxo preservados.")
        print(
            f"O SDK mostra o índice solicitado, mas o RTSP não confirmou {dimensions(resolution.expected)} com o outro fluxo preservado."
        )
    elif not is_rate and not timing and current == after and streams == original:
        print("O SDK mostra o novo codec. O RTSP ainda mostra o anterior.")
        print("Se persistir, pode ser necessário reiniciar a câmera em uma janela de manutenção.")
    elif current == before and streams == original and err is not None:
        print("Nenhuma alteração observada após o erro do SDK.")
    else:
        print("Não foi possível confirmar a troca com todos os demais parâmetros preservados.")
    print("Não repita a gravação. Use --consultar para conferir.")
    return 5


def parse_flow(value):
    key = value.strip().casefold().replace("á", "a")
    for f in Flow:
        if f.key == key:
            return f
    raise argparse.ArgumentTypeError("use principal ou secundario")


def parse_codec(value):
    code = {"H264": H264, "H.264": H264, "H265": H265, "H.265": H265}.get(value.strip().upper())
    if code is None:
        raise argparse.ArgumentTypeError("use H264 ou H265")
    return code


def parse_resolution(value):
    match = re.fullmatch(r"([1-9][0-9]{0,4})[xX×]([1-9][0-9]{0,4})", value.strip())
    if not match:
        raise argparse.ArgumentTypeError("informe largura x altura, por exemplo 1280x720")
    return tuple(map(int, match.groups()))


def parse_rate(value):
    if not re.fullmatch(r"[0-9]{1,10}", value.strip()) or not 16 <= int(value) <= 0x7FFFFFFD:
        raise argparse.ArgumentTypeError("informe o bitrate em kbps inteiros, por exemplo 768")
    return int(value)


def parse_fps(value):
    text = value.strip().replace(",", ".")
    if re.fullmatch(r"[0-9]{1,3}(?:[.][0-9]{1,6})?", text):
        for code, fps in enumerate(FPS[1:], 1):
            if Decimal(str(fps)) == Decimal(text):
                return code
    raise argparse.ArgumentTypeError("use um FPS numérico compatível com o SDK, por exemplo 10 ou 15")


def parse_gop(value):
    if not re.fullmatch(r"[0-9]{1,5}", value.strip()) or not 1 <= int(value) <= 0xFFFD:
        raise argparse.ArgumentTypeError("use um GOP inteiro positivo em quadros, por exemplo 20")
    return int(value)


def choose(prompt, parser, values):
    while True:
        answer = input(prompt).strip()
        if not answer or answer == "0":
            return None
        if answer in tuple(str(i + 1) for i in range(len(values))):
            return values[int(answer) - 1]
        try:
            return parser(answer)
        except argparse.ArgumentTypeError as exc:
            print(f"Opção inválida. {exc}.")


def prepare_video(camera, before, caps, args, restore):
    original = camera.native_streams() if camera.native else camera.streams()
    for f in Flow:
        formats, choices = caps[f][:2]
        fmt = ", ".join(codec_name(i) for i in sorted(formats))
        dims = ", ".join(f"{k}={w}x{h}" for k, (w, h) in sorted(choices.items()))
        print(f"Opções do {f.label} | {fmt} | índices nominais do SDK {dims or 'não informados'}")
    try:
        validate_streams(camera, before, original, caps)
    except UnknownSubstreamSize:
        if not h_substream_recovery(camera, before, caps, original):
            raise
        print("Secundário | SDK nº 1 (352x240 nominal) | RTSP observado", dimensions(original[1][1]))
        # restore_choice já exigiu o mesmo identificador, modelo, firmware, IP,
        # canal e todos os 115 bytes fora do índice de resolução secundário.
        if not (
            restore
            and isinstance(restore[1], Resolution)
            and restore == (Flow.SECUNDARIO, Resolution(3, H_SUB_RTSP[3]))
        ):
            print(
                "Tamanho sem correspondência confirmada. Apenas a restauração do índice 3 com o backup de resolução original é permitida."
            )
            print(
                "Use --voltar ARQUIVO.json com a cópia anterior à troca, sem --fluxo, --resolucao ou --aplicar."
            )
            if args.consultar or (not args.aplicar and args.fluxo is None and restore is None):
                print("Consulta parcial. Nenhuma gravação.")
                return None
            raise
        print(
            "Recuperação do secundário com backup conferido. Somente o retorno ao índice 3 será proposto."
        )
    camera.binding = (before, original, caps)
    if camera.onvif is not None:
        validate_streams(camera.onvif, *camera.binding)
    for f in Flow:
        alternatives = show_resolutions(camera, f, before, caps, original)
        if args.consultar:
            for destination in alternatives.values():
                report_destination(camera, f, before, caps, original, destination)
    return original


def operate(sdk, camera, folder, args):
    before = sdk.read()
    describe(before)
    caps = sdk.abilities()
    restore = restore_choice(camera, args.voltar, before) if args.voltar is not None else None
    if args.somente_sdk:
        check_sdk_channel(camera, before, caps)
        print("Somente SDK | GOP do canal 1 | sem ONVIF, RTSP ou ffprobe.")
        if restore and (not isinstance(restore[1], Timing) or restore[1].names() != ["gop"]):
            raise Falha("--somente-sdk aceita apenas backup exclusivo de GOP.")
        if not args.aplicar and restore is None and args.fluxo is None:
            show_sdk_gop(camera, before, caps)
            print("Somente consulta. Nenhuma gravação.")
            return 0
        original = None
    else:
        original = prepare_video(camera, before, caps, args, restore)
        if original is None:
            return 2
        if args.medir_gop:
            block = args.fluxo.block(Config.from_buffer_copy(before))
            print("Somente medição. Nenhuma gravação.")
            return 0 if camera.measure_gop(args.fluxo, block) else 4
        if not args.aplicar and args.voltar is None and args.fluxo is None:
            if args.consultar:
                report_changes(camera, caps, before)
                show_rates(camera, before, caps, original)
                print("Fluxos identificados. A aceitação de cada ajuste depende do firmware.")
            print("Somente consulta. Nenhuma gravação.")
            return 0
        if (
            args.aplicar
            and args.sem_onvif
            and all(
                item is None for item in (args.codec, args.bitrate, args.fps, args.gop, args.resolucao)
            )
        ):
            # Mostrar as opções no próprio menu sem login extra nem consultas ONVIF.
            report_changes(camera, caps, before)
            show_rates(camera, before, caps, original)
    flow, target, requested = args.fluxo, args.codec, args.bitrate
    if restore is not None:
        flow, target = restore
        if args.gop_experimental and (not isinstance(target, Timing) or target.names() != ["gop"]):
            raise Falha("--gop-experimental exige um backup exclusivo de GOP.")
        if isinstance(target, Bitrate):
            requested = target.value
    if flow is None:
        flow = choose("Fluxo [1] principal  [2] secundário  [Enter] sair > ", parse_flow, tuple(Flow))
    if flow is None:
        print("Cancelado. Nenhuma gravação.")
        return 0
    if args.fps is not None or args.gop is not None:
        target = Timing(args.fps, args.gop)
    if args.resolucao is not None:
        target = "resolution"
    if args.somente_sdk and target is None:
        target = "gop"
    if target is None and requested is None:
        print(f"Fluxo {flow.label} | atual {video(original[flow])}")
        target = choose(
            "Ajuste [1] H.264  [2] H.265  [3] Bitrate  [4] FPS  [5] GOP  [6] FPS e GOP  [7] Resolução  [Enter] sair > ",
            parse_codec,
            (*CODECS, "bitrate", "fps", "gop", "both", "resolution"),
        )
        if target is None:
            print("Cancelado. Nenhuma gravação.")
            return 0

    timing = None
    trial = False
    resolution = None
    is_rate = requested is not None or target == "bitrate"
    if isinstance(target, Resolution) or target == "resolution":
        active = before[flow.res_field]
        current = original[flow][1]
        if not isinstance(target, Resolution):
            options = resolution_options(camera, flow, before, caps, original)
            size = args.resolucao
            if size is None:
                if not options:
                    print(f"Sem alternativa de resolução para o {flow.label}. Nenhuma gravação.")
                    return 0
                print(
                    "Resoluções do",
                    flow.label,
                    "|",
                    "  ".join(
                        f"[{i}] {resolution_label(s, t)}" for i, (s, t) in enumerate(options.items(), 1)
                    ),
                )
                size = choose(
                    "Escolha o número ou o tamanho [Enter] sair > ", parse_resolution, tuple(options)
                )
                if size is None:
                    print("Cancelado. Nenhuma gravação.")
                    return 0
            if size == current:
                print(f"O RTSP do {flow.label} já entrega {dimensions(current)}. Nenhuma gravação.")
                return 0
            if size == caps[flow][1][active]:
                raise Falha(
                    f"{dimensions(size)} é o rótulo do índice {active} já ativo. O RTSP entrega {dimensions(current)}. Nenhuma gravação."
                )
            matches = [t for label, t in options.items() if size in (label, t.expected)]
            if len(matches) != 1:
                raise Falha(
                    "Tamanho sem índice alternativo único para este fluxo ou incompatível com as dimensões do outro fluxo. Nenhuma gravação."
                )
            target = matches[0]
        if target.index == active:
            if current != target.expected:
                raise Falha("O índice já está ativo, mas o RTSP difere do backup. Nenhuma gravação.")
            print("Resolução já restaurada. Nenhuma gravação.")
            return 0
        resolution = target
        check_resolution(camera, flow, before, caps, original, resolution)
        after = proposal(before, flow, resolution, camera, caps)
        answer = dimensions(resolution.expected).upper()
        nominal = caps[flow][1][resolution.index]
        if nominal != resolution.expected:
            print(f"Destino | {resolution_label(nominal, resolution)}. Confirme pelo tamanho RTSP.")
        print(
            f"Proposta para {camera.ip} | {flow.label} | RTSP {dimensions(current)} → {dimensions(resolution.expected)} (esperado)"
        )
        print(f"Alterar apenas {flow.attr}.byResolution | SDK nº {active} → nº {resolution.index}.")
        block = flow.block(Config.from_buffer_copy(before))
        print(
            f"Manter {codec_name(block.byVideoEncType)}, {fps_label(block.dwVideoFrameRate)} fps, "
            f"{read_rate(before, flow).value or '?'} kbps ({mode_name(block)}) e GOP {gop_label(block.wIntervalFrameI)}."
        )
        print(
            "O firmware pode entregar outro tamanho ou ajustar outros parâmetros. A releitura verificará os dois fluxos."
        )
    elif isinstance(target, Timing) or target in ("fps", "gop", "both"):
        block = flow.block(Config.from_buffer_copy(before))
        keys = (
            target.names()
            if isinstance(target, Timing)
            else (["fps", "gop"] if target == "both" else [target])
        )
        requested_fps = target.fps if isinstance(target, Timing) else None
        effective = None if args.somente_sdk else original[flow][1]
        options = timing_limits(camera, flow, block, caps, effective, keys, requested_fps)
        options.display(flow)
        if "gop" in keys and gop_read_only(caps, flow, block):
            raise Falha("O SDK marcou o GOP como somente leitura neste fluxo.")
        h_trial = keys == ["gop"] and native_gop_trial(camera, flow, block, caps, options)
        if h_trial:
            print(
                f"GOP atual do {flow.label} | {block.wIntervalFrameI} quadros. O SDK não anunciou a faixa."
            )
        if args.somente_sdk and keys != ["gop"]:
            raise Falha("Somente o GOP pode ser ajustado neste modo.")
        if not isinstance(target, Timing):
            fps = gop = None
            if target in ("fps", "both"):
                fps = choose("Novo FPS [Enter] sair > ", parse_fps, ())
                if fps is None:
                    print("Cancelado. Nenhuma gravação.")
                    return 0
            if target in ("gop", "both"):
                gop = choose("Novo GOP em quadros [Enter] sair > ", parse_gop, ())
                if gop is None:
                    print("Cancelado. Nenhuma gravação.")
                    return 0
            target = Timing(fps, gop)
        answer = target.confirmation()
        timing = target.differences(block)
        if not timing.fields():
            print(f"O fluxo {flow.label} já está com os valores solicitados. Nenhuma gravação.")
            return 0
        if not before_timing(block, timing.names()).valid():
            raise Falha(
                "Valor atual de FPS ou GOP desconhecido. Não foi possível garantir a restauração do campo escolhido."
            )
        trial = h_trial or args.gop_experimental
        if trial:
            if options.gop is not None:
                options.validate(timing, args.voltar is not None)
                raise Falha(
                    "Há limites de GOP informados. Retire --gop-experimental e use o modo normal."
                )
            if (
                timing.names() != ["gop"]
                or not 1 <= timing.gop < AUTO_GOP
                or not experimental_gop_available(camera, flow, block, caps, options)
            ):
                raise Falha("GOP experimental indisponível para esta câmera, firmware ou configuração.")
            if not h_trial and args.voltar is None and timing.gop >= block.wIntervalFrameI:
                raise Falha(
                    "O teste sem faixa permite somente reduzir o GOP. Para restaurar, use --voltar com a cópia."
                )
            print("GOP experimental | sem faixa anunciada. O firmware pode recusar ou ajustar o valor.")
            if h_trial:
                print(
                    f"Para voltar ao valor atual, selecione GOP {block.wIntervalFrameI} no mesmo modo."
                )
            else:
                print("Para desfazer, use --voltar com o backup e --gop-experimental.")
        else:
            options.validate(timing, args.voltar is not None)
        if trial or args.somente_sdk:
            answer = f"GOP {gop_label(timing.gop)}"
        target = timing
        after = proposal(before, flow, target, camera, caps)
        if args.somente_sdk:
            print(
                f"Proposta para {camera.ip} | {flow.label} | {codec_name(block.byVideoEncType)} | resolução SDK nº {block.byResolution}"
            )
            print(
                f"Manter {fps_label(block.dwVideoFrameRate)} fps, {read_rate(before, flow).value or '?'} kbps ({mode_name(block)}) e o fluxo {flow.other.label}."
            )
        else:
            print(f"Proposta para {camera.ip} | {flow.label} | {video(original[flow])}")
        describe_timing(flow, block, timing)
    elif is_rate:
        old = read_rate(before, flow)
        if old.value is None:
            raise Falha(
                "Bitrate atual automático ou desconhecido. Não é possível restaurá-lo com segurança."
            )
        if old.value == requested:
            print(f"O fluxo {flow.label} já está em {requested} kbps. Nenhuma gravação.")
            return 0
        block = flow.block(Config.from_buffer_copy(before))
        source, limits = rate_limits(camera, flow, block, caps, original[flow][1])
        print(f"Bitrate do {flow.label} | {mode_name(block)} | opções do {source} | {limits}")
        if requested is None:
            requested = choose("Novo bitrate em kbps [Enter] sair > ", parse_rate, ())
            if requested is None or requested == old.value:
                print("Nenhuma gravação.")
                return 0
        if isinstance(target, Bitrate):
            if not limits.accepts(requested):
                raise Falha("O bitrate do backup está fora dos limites atuais.")
        else:
            target = encode_rate(requested, old, limits, source)
        after = proposal(before, flow, target, camera, caps)
        print(
            f"Proposta para {camera.ip} | {flow.label} | {old.value} → {requested} kbps ({mode_name(block)})"
        )
        if block.byBitrateType == 0:
            print("Em VBR, o consumo efetivo varia com a cena.")
        print(f"Manter {video(original[flow])}, modo de bitrate, qualidade, FPS, GOP e áudio.")
        print(f"Somente o campo {flow.attr}.dwVideoBitrate pode mudar no bloco de 116 bytes.")
        answer = str(requested)
    else:
        if rtsp_codec(before[flow.field]) == target:
            print(
                f"O fluxo {flow.label} já está em {codec_name(target)} no SDK e RTSP. Nenhuma gravação."
            )
            return 0
        after = proposal(before, flow, target, camera, caps)
        print(
            f"Proposta para {camera.ip} | {flow.label} | {codec_name(before[flow.field])} → {codec_name(target)}"
        )
        print(
            f"Manter {original[flow][1][0]}x{original[flow][1][1]}, FPS, bitrate, GOP, áudio e demais parâmetros."
        )
        print(f"Somente {flow.attr}.byVideoEncType muda (1 byte dos 116 do canal 1).")
        answer = "H264" if target == H264 else "H265"
    if args.somente_sdk:
        if not isinstance(target, Timing) or target.names() != ["gop"]:
            raise Falha("Operação fora do modo exclusivo de GOP.")
    else:
        print(f"Fluxo {flow.other.label} a preservar | {video(original[flow.other])}")
    if not args.aplicar and args.voltar is None:
        print("Prévia. Nenhuma gravação. Para confirmar, acrescente --aplicar.")
        return 0
    print("A transmissão e a gravação podem ser interrompidas temporariamente.")
    if input(f"Digite {answer} para gravar uma vez ou Enter para cancelar > ").strip().upper() != answer:
        print("Cancelado. Nenhuma gravação.")
        return 0
    if (
        not camera.unchanged(sdk)
        or (not args.somente_sdk and camera.streams() != original)
        or sdk.abilities() != caps
        or (is_rate and rate_limits(camera, flow, block, caps, original[flow][1]) != (source, limits))
        or (
            timing
            and timing_limits(camera, flow, block, caps, effective, keys, requested_fps) != options
        )
        or sdk.read() != before
    ):
        raise Falha("O estado da câmera mudou durante a confirmação. Nenhuma gravação.")
    try:
        path = backup(
            camera, before, folder, flow, is_rate, timing, original[flow][1] if resolution else None
        )
    except OSError:
        raise Falha("Não foi possível salvar o backup na pasta atual. Nenhuma gravação.") from None
    print(f"Backup antes da troca em {path}", flush=True)
    if (resolution or trial or args.somente_sdk) and args.voltar is None:
        command = ["python", sys.argv[0], camera.ip, "--sdk", str(args.sdk)]
        if args.somente_sdk:
            command.append("--somente-sdk")
        elif args.sem_onvif:
            command.append("--sem-onvif")
        if args.gop_experimental:
            command.append("--gop-experimental")
        print("Para solicitar a restauração depois da conferência, execute na mesma pasta", flush=True)
        print(shlex.join([*command, "--voltar", str(path)]), flush=True)
    print("Enviando uma única configuração ao canal 1...", flush=True)
    err = sdk.send(before, after, flow, target)
    if err is not None:
        print(f"SetDVRConfig retornou erro {err}. Vou apenas reler.")
    else:
        print("SDK aceitou o pedido. Aguardando a releitura.")
    if args.somente_sdk:
        return verify_sdk_gop(sdk, camera, before, after, flow, timing, err)
    result = verify(sdk, camera, before, after, original, flow, err, is_rate, timing, resolution)
    if result == 0 and trial:
        print("Configuração conferida. A medição seguinte é somente leitura.")
        camera.measure_gop(flow, flow.block(Config.from_buffer_copy(after)))
    return result


def arguments(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
        add_help=False,
        epilog="""Exemplos com o ZIP ou a pasta do SDK oficial da Hikvision
  %(prog)s 192.0.2.10 --sdk hik.zip --consultar
  %(prog)s 192.0.2.10 --sdk hik.zip --somente-sdk --aplicar
  %(prog)s 192.0.2.10 --sdk hik.zip --somente-sdk --fluxo secundario --gop 12 --aplicar
  %(prog)s 192.0.2.10 --sdk hik.zip --conferir-senha --sem-onvif --aplicar
  %(prog)s 192.0.2.10 --sdk hik.zip --fluxo secundario --medir-gop
  %(prog)s 192.0.2.20 --sdk hik.zip --aplicar
  %(prog)s 192.0.2.10 --sdk hik.zip --fluxo principal --codec H265 --aplicar
  %(prog)s 192.0.2.20 --sdk hik.zip --fluxo secundario --codec H264 --aplicar
  %(prog)s 192.0.2.10 --sdk hik.zip --fluxo secundario --bitrate 768 --aplicar
  %(prog)s 192.0.2.10 --sdk hik.zip --fluxo principal --fps 15
  %(prog)s 192.0.2.10 --sdk hik.zip --fluxo principal --resolucao 1280x720
  %(prog)s 192.0.2.10 --sdk hik.zip --fluxo secundario --gop 20 --aplicar
  %(prog)s 192.0.2.10 --sdk hik.zip --fluxo principal --fps 15 --gop 30 --aplicar
  %(prog)s 192.0.2.10 --sdk hik.zip --voltar copia.json

Comece com --consultar em cada revisão da câmera. Sem ONVIF, o SDK precisa
informar a identidade, o canal único e, por padrão, as opções do parâmetro escolhido.
Com --aplicar, o programa pergunta pelas opções omitidas.
Para uma prévia, use --fluxo e o ajuste escolhido, sem --aplicar.
--fps e --gop podem ser usados juntos. As demais opções de ajuste são individuais.
--gop-experimental aceita somente --fluxo e --gop ou --voltar de um GOP isolado.
Em --somente-sdk, escolha o fluxo e o GOP, sem ONVIF, RTSP ou ffprobe.
Na H3c e H8c do README sem faixa de GOP, confirme o teste com GOP e o valor.
Para o menu geral com conferência RTSP, use --sem-onvif --aplicar.
--voltar propõe restaurar apenas os campos do fluxo indicado na cópia.
A gravação exige confirmação e gera um backup JSON na pasta de execução.
Não há repetição automática da gravação nem reinicialização da câmera.""",
    )
    parser.add_argument("-h", "--help", "--ajuda", action="help", help="exibir esta ajuda")
    parser.add_argument(
        "--versao",
        "--version",
        action="version",
        version="EZVIZ Codec 2.10",
        help="exibir a versão e sair",
    )
    parser.add_argument(
        "ip",
        nargs="?",
        type=ipaddress.IPv4Address,
        metavar="IP",
        help="IPv4 da câmera, solicitado se omitido",
    )
    parser.add_argument(
        "--sdk",
        type=Path,
        required=True,
        metavar="PACOTE",
        help="HCNetSDK Linux64 oficial (ZIP, TAR ou pasta)",
    )
    parser.add_argument(
        "--fluxo",
        type=parse_flow,
        metavar="{principal,secundario}",
        help="fluxo escolhido (aceita secundário com acento)",
    )
    parser.add_argument(
        "--sem-onvif", action="store_true", help="usar apenas SDK e RTSP, sem consultar o ONVIF"
    )
    parser.add_argument(
        "--somente-sdk",
        action="store_true",
        help="consultar, ajustar ou restaurar apenas o GOP com HCNetSDK, sem ONVIF e sem RTSP",
    )
    parser.add_argument(
        "--conferir-senha",
        action="store_true",
        help="pedir a senha duas vezes e comparar localmente antes do único login",
    )
    parameter = parser.add_mutually_exclusive_group()
    parameter.add_argument(
        "--resolucao",
        "--resolução",
        type=parse_resolution,
        metavar="LxA",
        help="resolução nominal ou tamanho RTSP mapeado para um índice alternativo do SDK, por exemplo 1280x720",
    )
    parameter.add_argument(
        "--codec",
        type=parse_codec,
        metavar="{H264,H265}",
        help="codec de destino (aceita H.264 e H.265)",
    )
    parameter.add_argument(
        "--bitrate",
        type=parse_rate,
        metavar="KBPS",
        help="bitrate de vídeo em kbps, mantendo VBR ou CBR",
    )
    parser.add_argument(
        "--fps", type=parse_fps, metavar="FPS", help="quadros por segundo, mantendo GOP se omitido"
    )
    parser.add_argument(
        "--gop",
        type=parse_gop,
        metavar="QUADROS",
        help="intervalo entre quadros I, mantendo FPS se omitido",
    )
    parser.add_argument(
        "--gop-experimental",
        action="store_true",
        help="teste explícito de GOP sem faixa nas revisões documentadas. Na C1C, somente reduzir ou restaurar",
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--medir-gop",
        action="store_true",
        help="medir FPS e intervalo entre quadros-chave via RTSP, com --fluxo e sem gravação",
    )
    action.add_argument(
        "--consultar", action="store_true", help="consultar os dois fluxos, sem gravação (padrão)"
    )
    action.add_argument("--aplicar", action="store_true", help="escolher e confirmar uma única troca")
    action.add_argument(
        "--voltar", type=Path, metavar="COPIA.json", help="desfazer a troca a partir do backup"
    )
    args = parser.parse_args(argv)
    timing = args.fps is not None or args.gop is not None
    other = args.codec is not None or args.bitrate is not None or args.resolucao is not None
    if args.somente_sdk:
        args.sem_onvif = True
        if other or args.fps is not None or args.medir_gop:
            parser.error(
                "--somente-sdk aceita somente consulta, ajuste ou restauração de GOP, sem medição RTSP"
            )
    if timing and other:
        parser.error("use --fps e/ou --gop separadamente de --codec, --resolucao e --bitrate")
    if (
        args.gop_experimental
        and args.voltar is None
        and (args.gop is None or args.fps is not None or args.fluxo is None)
    ):
        parser.error("--gop-experimental requer --fluxo e apenas --gop, ou --voltar")
    if args.medir_gop and (args.fluxo is None or timing or other):
        parser.error("use --medir-gop com --fluxo e sem parâmetros de ajuste")
    chosen = (args.fluxo is not None, timing or other)
    if (args.consultar or args.voltar is not None) and any(chosen):
        parser.error("--consultar e --voltar não usam --fluxo nem parâmetros de ajuste")
    if not args.aplicar and not args.medir_gop and any(chosen) and not all(chosen):
        parser.error("para uma prévia, use --fluxo com o ajuste escolhido. Para o menu, use --aplicar")
    if args.voltar is not None:
        args.voltar = args.voltar.expanduser().resolve()
    args.sdk = args.sdk.expanduser().resolve()
    return args


def local_password(host, confirm):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        password = getpass.getpass(f"Senha local de admin em {host} (oculta) > ")
        if not password:
            return None
        if "\0" in password:
            raise Falha("Senha com caractere nulo. Nenhum login enviado.")
        if password != password.strip() or not password.isprintable():
            print("A senha tem espaços nas extremidades ou caracteres não imprimíveis.")
            if (
                input(
                    "Para manter a senha exatamente como digitada, digite MANTER ou Enter para sair > "
                ).strip()
                != "MANTER"
            ):
                return None
        if confirm and password != getpass.getpass("Repita a senha local (oculta) > "):
            raise Falha("As duas entradas são diferentes. Nenhum login enviado.")
        return password


def main():
    args = arguments()
    if sys.platform != "linux" or platform.machine() not in ("x86_64", "amd64"):
        raise Falha("Esta versão requer Linux x86-64.")
    if not args.somente_sdk and not shutil.which("ffprobe"):
        raise Falha("Instale ffprobe (pacote ffmpeg).")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if args.ip is None:
        try:
            args.ip = ipaddress.IPv4Address(input("IP da C1C, H3c ou H8c > ").strip())
        except ValueError:
            raise Falha("IPv4 inválido.") from None
    host = str(args.ip)
    orig_dir = Path.cwd()
    mode = "confirmação obrigatória" if args.aplicar or args.voltar else "somente leitura"
    print(f"EZVIZ Codec 2.10 | C1C, H3c e H8c | {mode}", flush=True)
    with tempfile.TemporaryDirectory(prefix="ezviz-hc-") as temp:
        folder = Path(temp).resolve()
        unpack(args.sdk, folder)
        os.chdir(folder)
        sdk = None
        try:
            sdk = SDK(folder)
            password = local_password(host, args.conferir_senha)
            if not password:
                print("Cancelado.")
                return 0
            camera = Camera(host, 80, "admin", password)
            sdk.open(host, password)
            try:
                camera.start(sdk, args.sem_onvif)
            except (MissingDeviceInfo, NoOnvif) as exc:
                if not args.consultar:
                    raise
                print(exc)
                print("Consulta parcial do canal 1. Não foi possível validar a identidade para ajustes.")
                describe(sdk.read())
                return 2
            return operate(sdk, camera, orig_dir, args)
        except BaseException:
            if sdk and sdk.attempted:
                mode = "--somente-sdk " if args.somente_sdk else ""
                print(
                    f"Houve tentativa de gravação. Confira o estado com {mode}--consultar antes de prosseguir."
                )
            raise
        finally:
            if sdk:
                sdk.close()
            os.chdir(orig_dir)


if __name__ == "__main__":
    try:
        status = main()
    except (KeyboardInterrupt, EOFError, getpass.GetPassWarning):
        print("Operação interrompida. Use um terminal interativo.")
        status = 1
    except Falha as exc:
        print(exc)
        status = 2
    except Exception as exc:  # noqa: BLE001
        # Não revelar a URI autenticada ou a resposta da câmera.
        print("Falha local ou resposta inválida.", type(exc).__name__)
        status = 3
    sys.exit(status)

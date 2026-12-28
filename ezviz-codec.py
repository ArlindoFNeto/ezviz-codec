#!/usr/bin/env python3
"""EZVIZ Codec 2.2 | H3c e H8c | Linux x86-64
Altere codec, bitrate, FPS ou GOP, mantendo os demais parâmetros de vídeo.
Escolha um fluxo por vez. Sem --aplicar ou --voltar, nenhuma alteração é enviada.
Usa Python 3.10+, ffprobe 7+, ONVIF, RTSP e o HCNetSDK oficial da Hikvision.
A senha local é solicitada pelo terminal. Não são usadas credenciais da nuvem.
"""

import argparse
import base64
import ctypes as C
import getpass
import hashlib
import ipaddress
import json
import os
import platform
import re
import resource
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

MODEL_PATTERN = re.compile(r"^(?:CS-)?H[38]C(?:[-_ ].+)?$", re.IGNORECASE)
# Combinações de modelo e firmware observadas nas duas câmeras.
KNOWN_DEVICES = {
    ("CS-H3C-R100-1K2WFL", "V5.3.8 build 251021"),
    ("CS-H8C-R100-1K2WKFL-BR", "V5.3.8 build 230920"),
}
H264, H265 = 1, 10
CODECS = (H264, H265)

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
            root = ET.fromstring(raw)
        except ET.ParseError:
            raise Falha(f"{method}: HTTP {status}, resposta sem XML ONVIF válido.")
        except (OSError, ValueError) as err:
            raise Falha(
                f"{method}: erro de conexão ou autenticação ({type(err).__name__}). Confira IP e porta ONVIF."
            )
        resp = root.find(".//{*}" + method + "Response")
        if resp is None or status != 200:
            raise Falha(f"{method} sem resposta válida (HTTP {status}).")
        return resp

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
        self.model = val(info, "Model")
        self.firmware = val(info, "FirmwareVersion")
        # O número de série nunca é exibido nem armazenado em texto claro.
        serial = val(info, "SerialNumber")
        self.identity = hashlib.sha256(serial.encode()).hexdigest() if serial else None
        if not self.firmware or not MODEL_PATTERN.fullmatch(self.model):
            raise Falha("Modelo fora das famílias H3c e H8c ou firmware ausente. Nenhuma gravação.")
        if any(not s.isprintable() or len(s) > 128 for s in (self.model, self.firmware)):
            raise Falha("Identificação inválida.")
        print(f"Câmera {self.model} | firmware {self.firmware}")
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

    def probe(self, n):
        # A senha segue pela entrada padrão. Não mostrar a saída de erro do ffprobe.
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-rtsp_transport",
            "tcp",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,width,height",
            "-of",
            "json",
            "-/i",
            "/dev/stdin",
        ]
        env = {k: v for k, v in os.environ.items() if k not in ("FFREPORT", "LD_LIBRARY_PATH")}
        try:
            p = subprocess.run(
                cmd, input=self.uris[n].encode(), capture_output=True, timeout=15, env=env, check=True
            )
            s = json.loads(p.stdout)["streams"][0]
            codec = {"h264": 1, "hevc": 10}[s["codec_name"].lower()]
            dims = int(s["width"]), int(s["height"])
            if min(dims) <= 0:
                raise ValueError
            return codec, dims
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
            )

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


def video(result):
    if result is None:
        return "indisponível"
    code, (width, height) = result
    return f"{codec_name(code)} {width}x{height}"


def codec_name(code):
    return {H264: "H.264", H265: "H.265"}.get(code, f"código {code}")


# Tipos do HCNetSDK Linux64. Dados em ordem nativa da biblioteca, não da rede.
B, W, D, L = C.c_uint8, C.c_uint16, C.c_uint32, C.c_int32
P, S = C.c_void_p, C.c_char_p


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
    ) != (28, 116, 20, 104, 8, 92, 12, 96, 16, 100):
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
            raise Falha(f"Login nativo na porta 8000 falhou. Código {self.last()}. Não vou repetir.")

    def close(self):
        if self.uid >= 0:
            self.logout(self.uid)
        self.cleanup()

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
        or before[flow.field] not in CODECS
    ):
        raise Falha("Bloco de configuração ou fluxo inválido.")
    expected = bytearray(before)
    if isinstance(target, Timing):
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
        valid = target in CODECS and before[flow.field] != target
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
    name = "H264" if block.byVideoEncType == H264 else "H265"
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


def sdk_timing_nodes(root):
    def nodes(item):
        # Em alguns firmwares existem listas distintas de FPS para PAL e NTSC.
        rates = tuple(
            (child.tag.split("}")[-1], val(child, "Range"))
            for child in item
            if child.tag.split("}")[-1].startswith("VideoFrameRate") and val(child, "Range")
        )
        gop = tuple(
            (val(child, "Min"), val(child, "Max"))
            for child in item.findall("{*}IntervalFrameI")
            if val(child, "Min") or val(child, "Max")
        )
        return rates, gop

    return (
        nodes(root),
        tuple(
            (int(val(e, "Index")), nodes(e))
            for e in root.findall("{*}VideoResolutionList/{*}VideoResolutionEntry")
            if val(e, "Index").isdecimal()
        ),
    )


def int_range(pair):
    if len(pair) != 2 or not all(re.fullmatch(r"[0-9]{1,9}", s) for s in pair):
        raise Falha("Faixa numérica de FPS ou GOP inválida.")
    lo, hi = map(int, pair)
    if hi < lo or hi < 1:
        raise Falha("Intervalo de FPS ou GOP inconsistente.")
    return max(1, lo), hi


def sdk_timing(caps, flow, block, has_onvif_rates):
    if len(caps[flow]) < 4:
        return TimingLimits()
    general, entries = caps[flow][3]
    result = TimingLimits()
    for rates, intervals in [general] + [opts for res, opts in entries if res == block.byResolution]:
        sets = []
        for _, text in rates:
            if not re.fullmatch(r"\d{1,3}(?:\s*,\s*\d{1,3})*", text):
                raise Falha("Lista de FPS do SDK inválida.")
            codes = set(map(int, text.split(",")))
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


def timing_limits(camera, flow, block, caps, effective):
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
    return result.combine(sdk_timing(caps, flow, block, result.fps is not None))


def before_timing(block, keys):
    return Timing(
        block.dwVideoFrameRate if "fps" in keys else None,
        block.wIntervalFrameI if "gop" in keys else None,
    )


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
        try:
            source, limits = rate_limits(camera, flow, block, caps, original[flow][1])
            print(f"Opções de bitrate do {flow.label} | {source} | {limits}")
        except Falha as exc:
            print(f"Opções de bitrate do {flow.label} indisponíveis. {exc}")
            if "acesso negado" in str(exc):
                break
        try:
            timing_limits(camera, flow, block, caps, original[flow][1]).display(flow)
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


def validate_streams(camera, raw, rtsp, caps):
    """Conferir os dois encoders e as dimensões observadas, sem normalizar campos."""
    if len(raw) != SIZE or Config.from_buffer_copy(raw).dwSize != SIZE:
        raise Falha("Tamanho de configuração inválido.")
    if len(rtsp) != 2 or not all(rtsp) or not smaller(rtsp[1][1], rtsp[0][1]):
        raise Falha("Não foi possível distinguir os dois fluxos RTSP.")
    cfg = Config.from_buffer_copy(raw)
    for flow in Flow:
        block = flow.block(cfg)
        formats, sizes = caps[flow][:2]
        dims = sizes.get(block.byResolution)
        encoded, effective = rtsp[flow]
        nominal = camera.profiles[flow][1]
        if encoded not in CODECS or encoded != block.byVideoEncType or encoded not in formats:
            raise Falha(f"Codec inconsistente entre SDK e RTSP no fluxo {flow.label}.")
        if dims == nominal == effective:
            continue
        # Nas H8c e H3c verificadas, o índice 3 é nominalmente 704x480.
        # O ONVIF pode indicar o tamanho nominal ou os 768x432 do RTSP.
        if not (
            flow == Flow.SECUNDARIO
            and block.byResolution == 3
            and dims == (704, 480)
            and effective == (768, 432)
            and nominal in (dims, effective)
            and ((camera.model.upper(), camera.firmware) in KNOWN_DEVICES or nominal == dims)
        ):
            raise Falha(f"Resolução divergente no fluxo {flow.label}. Verifique SDK, ONVIF e RTSP.")
        print("Secundário | índice 3 do SDK (704x480 nominal) e RTSP 768x432. Índice mantido.")


def proposal(before, flow, target, camera, caps):
    cfg = Config.from_buffer_copy(before)
    block = flow.block(cfg)
    use_count = camera.profiles[flow][3]
    if not use_count.isdecimal() or int(use_count) > 1:
        raise Falha("O encoder escolhido pode ser compartilhado por vários perfis.")
    if block.bySmartCodec != 0 or block.byDepthMapEnable == 1:
        raise Falha(f"Verifique o SmartCodec e o modo de profundidade do fluxo {flow.label}.")
    # Manter o conteúdo binário do GET, inclusive códigos de FPS desconhecidos.
    if isinstance(target, Timing):
        for name, value in target.fields():
            setattr(block, name, value)
    elif isinstance(target, Bitrate):
        if block.byBitrateType not in (0, 1):
            raise Falha("O SDK não identificou o modo de bitrate como VBR ou CBR.")
        block.dwVideoBitrate = target.raw
    else:
        if target not in CODECS or target not in caps[flow][0]:
            raise Falha(f"O SDK não anuncia {codec_name(target)} para o fluxo {flow.label}.")
        block.byVideoEncType = target
    after = bytes(cfg)
    check_change(before, after, flow, target)
    return after


def backup(camera, raw, folder, flow, is_rate=False, timing=None):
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
    if timing:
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
    is_timing = (
        data.get("versao") == 4
        and data.get("parametros") in (["fps"], ["gop"], ["fps", "gop"])
        and "parametro" not in data
    )
    if is_timing or (
        "parametros" not in data and (is_rate or (data.get("versao") == 2 and "parametro" not in data))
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
    if flow is None or old[flow.field] not in CODECS:
        raise Falha("Fluxo ou codec inválido no backup.")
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


def other_changes(current, expected, flow, is_rate=False, timing=None):
    selected = {flow.rate_field if is_rate else flow.field}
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


def verify(sdk, camera, before, after, original, flow, err, is_rate=False, timing=None):
    target = after[flow.field]
    expected = list(original)
    expected[flow] = (target, original[flow][1])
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
            extra = other_changes(current, after, flow, is_rate, timing)
            if extra:
                print("A câmera alterou outros campos do SDK. Confira", ", ".join(extra))
                break
            if current[flow.field] not in (before[flow.field], target):
                print("O SDK retornou um codec inesperado para o fluxo escolhido.")
                break
        if streams[flow.other] and streams[flow.other] != original[flow.other]:
            print(f"Atenção! O RTSP do fluxo {flow.other.label} mudou.")
            break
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
    if not is_rate and not timing and current == after and streams == original:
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


def operate(sdk, camera, folder, args):
    before = sdk.read()
    describe(before)
    original = camera.streams()
    caps = sdk.abilities()
    for f in Flow:
        formats, choices = caps[f][:2]
        fmt = ", ".join(codec_name(i) for i in sorted(formats))
        dims = ", ".join(f"{k}={w}x{h}" for k, (w, h) in sorted(choices.items()))
        print(f"Opções do {f.label} | {fmt} | resoluções {dims or 'não informadas'}")
    validate_streams(camera, before, original, caps)
    if not args.aplicar and args.voltar is None and args.fluxo is None:
        if args.consultar:
            show_rates(camera, before, caps, original)
        print("Somente consulta. Nenhuma gravação.")
        return 0
    flow, target, requested = args.fluxo, args.codec, args.bitrate
    if args.voltar is not None:
        flow, target = restore_choice(camera, args.voltar, before)
        if isinstance(target, Bitrate):
            requested = target.value
    if flow is None:
        flow = choose("Fluxo [1] principal  [2] secundário  [Enter] sair > ", parse_flow, tuple(Flow))
    if flow is None:
        print("Cancelado. Nenhuma gravação.")
        return 0
    if args.fps is not None or args.gop is not None:
        target = Timing(args.fps, args.gop)
    if target is None and requested is None:
        print(f"Fluxo {flow.label} | atual {video(original[flow])}")
        target = choose(
            "Ajuste [1] H.264  [2] H.265  [3] Bitrate  [4] FPS  [5] GOP  [6] FPS e GOP  [Enter] sair > ",
            parse_codec,
            (*CODECS, "bitrate", "fps", "gop", "both"),
        )
        if target is None:
            print("Cancelado. Nenhuma gravação.")
            return 0

    timing = None
    is_rate = requested is not None or target == "bitrate"
    if isinstance(target, Timing) or target in ("fps", "gop", "both"):
        block = flow.block(Config.from_buffer_copy(before))
        options = timing_limits(camera, flow, block, caps, original[flow][1])
        options.display(flow)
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
        options.validate(timing, args.voltar is not None)
        target = timing
        after = proposal(before, flow, target, camera, caps)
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
        if before[flow.field] == target:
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
    print(f"Fluxo {flow.other.label} a preservar | {video(original[flow.other])}")
    if not args.aplicar and args.voltar is None:
        print("Prévia. Nenhuma gravação. Para confirmar, acrescente --aplicar.")
        return 0
    print("A transmissão e a gravação podem ser interrompidas temporariamente.")
    if input(f"Digite {answer} para gravar uma vez ou Enter para cancelar > ").strip().upper() != answer:
        print("Cancelado. Nenhuma gravação.")
        return 0
    if (
        camera.video_profiles(camera.media) != camera.profiles
        or camera.streams() != original
        or sdk.abilities() != caps
        or (is_rate and rate_limits(camera, flow, block, caps, original[flow][1]) != (source, limits))
        or (timing and timing_limits(camera, flow, block, caps, original[flow][1]) != options)
        or sdk.read() != before
    ):
        raise Falha("O estado da câmera mudou durante a confirmação. Nenhuma gravação.")
    try:
        path = backup(camera, before, folder, flow, is_rate, timing)
    except OSError:
        raise Falha("Não foi possível salvar o backup na pasta atual. Nenhuma gravação.") from None
    print(f"Backup antes da troca em {path}", flush=True)
    print("Enviando uma única configuração ao canal 1...", flush=True)
    err = sdk.send(before, after, flow, target)
    if err is not None:
        print(f"SetDVRConfig retornou erro {err}. Vou apenas reler.")
    else:
        print("SDK aceitou o pedido. Aguardando a releitura.")
    return verify(sdk, camera, before, after, original, flow, err, is_rate, timing)


def arguments(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
        add_help=False,
        epilog="""Exemplos com o ZIP ou a pasta do SDK oficial da Hikvision
  %(prog)s 192.0.2.10 --sdk hik.zip --consultar
  %(prog)s 192.0.2.20 --sdk hik.zip --aplicar
  %(prog)s 192.0.2.10 --sdk hik.zip --fluxo principal --codec H265 --aplicar
  %(prog)s 192.0.2.20 --sdk hik.zip --fluxo secundario --codec H264 --aplicar
  %(prog)s 192.0.2.10 --sdk hik.zip --fluxo secundario --bitrate 768 --aplicar
  %(prog)s 192.0.2.10 --sdk hik.zip --fluxo principal --fps 15
  %(prog)s 192.0.2.10 --sdk hik.zip --fluxo secundario --gop 20 --aplicar
  %(prog)s 192.0.2.10 --sdk hik.zip --fluxo principal --fps 15 --gop 30 --aplicar
  %(prog)s 192.0.2.10 --sdk hik.zip --voltar copia.json

Com --aplicar, o programa pergunta pelas opções omitidas.
Para uma prévia, use --fluxo e o ajuste escolhido, sem --aplicar.
--fps e --gop podem ser usados juntos. As demais opções de ajuste são individuais.
--voltar propõe restaurar apenas os campos do fluxo indicado na cópia.
A gravação exige confirmação e gera um backup JSON na pasta de execução.
Não há repetição automática da gravação nem reinicialização da câmera.""",
    )
    parser.add_argument("-h", "--help", "--ajuda", action="help", help="exibir esta ajuda")
    parser.add_argument(
        "--versao",
        "--version",
        action="version",
        version="EZVIZ Codec 2.2",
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
    parameter = parser.add_mutually_exclusive_group()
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
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--consultar", action="store_true", help="consultar os dois fluxos, sem gravação (padrão)"
    )
    action.add_argument("--aplicar", action="store_true", help="escolher e confirmar uma única troca")
    action.add_argument(
        "--voltar", type=Path, metavar="COPIA.json", help="desfazer a troca a partir do backup"
    )
    args = parser.parse_args(argv)
    timing = args.fps is not None or args.gop is not None
    other = args.codec is not None or args.bitrate is not None
    if timing and other:
        parser.error("use --fps e/ou --gop separadamente de --codec e --bitrate")
    chosen = (args.fluxo is not None, timing or other)
    if (args.consultar or args.voltar is not None) and any(chosen):
        parser.error("--consultar e --voltar não usam --fluxo nem parâmetros de ajuste")
    if not args.aplicar and any(chosen) and not all(chosen):
        parser.error("para uma prévia, use --fluxo com o ajuste escolhido. Para o menu, use --aplicar")
    if args.voltar is not None:
        args.voltar = args.voltar.expanduser().resolve()
    args.sdk = args.sdk.expanduser().resolve()
    return args


def main():
    args = arguments()
    if sys.platform != "linux" or platform.machine() not in ("x86_64", "amd64"):
        raise Falha("Esta versão requer Linux x86-64.")
    if not shutil.which("ffprobe"):
        raise Falha("Instale ffprobe (pacote ffmpeg).")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if args.ip is None:
        try:
            args.ip = ipaddress.IPv4Address(input("IP da H3c ou H8c > ").strip())
        except ValueError:
            raise Falha("IPv4 inválido.") from None
    host = str(args.ip)
    orig_dir = Path.cwd()
    mode = "confirmação obrigatória" if args.aplicar or args.voltar else "somente leitura"
    print(f"EZVIZ Codec 2.2 | H3c e H8c | {mode}", flush=True)
    with tempfile.TemporaryDirectory(prefix="ezviz-hc-") as temp:
        folder = Path(temp).resolve()
        unpack(args.sdk, folder)
        os.chdir(folder)
        sdk = None
        try:
            sdk = SDK(folder)
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                password = getpass.getpass("Senha local da câmera (oculta): ")
            if not password:
                print("Cancelado.")
                return 0
            camera = Camera(host, 80, "admin", password)
            camera.discover()
            sdk.open(host, password)
            return operate(sdk, camera, orig_dir, args)
        except BaseException:
            if sdk and sdk.attempted:
                print(
                    "Houve tentativa de gravação. Confira o estado com --consultar antes de prosseguir."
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

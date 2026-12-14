#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
VM40 -> DaVinci Resolve: identifica, sincroniza e substitui a fala da câmera
pelo áudio gravado internamente nos transmissores do VM40.

Só precisa do Python 3 (3.8 ou mais novo). Não usa numpy, scipy nem ffmpeg.
ffmpeg ou afconvert só entram, se já existirem no Mac, para câmera com áudio
comprimido (AAC). Áudio PCM em MP4 e MOV, como o da Sony A7 V, é lido direto.

ETAPAS (Terminal, com o Resolve aberto no projeto e na timeline certos):
  python3 vm40_sync.py preparar              # passos 1 a 4. Só lê: SSD, Resolve e timeline.
  python3 vm40_sync.py aplicar --confirmo    # passos 5 e 6, na cópia "<nome> - VM40".
  python3 vm40_sync.py verificar             # passos 7 e 8: confere e escreve o relatório.
Etapas avulsas: inventario | timeline | analisar.

Sem scripting externo liberado, as etapas que falam com o Resolve rodam no
Console do Resolve (Workspace > Console > Py3):
  VM40_ARGS = "timeline"
  exec(open("/caminho/vm40_sync.py", encoding="utf-8").read())

Regras que o script segue: nada no SSD é apagado, movido, renomeado ou
reescrito (os originais só são abertos para leitura). WAVs recortados vão para
uma pasta nova. A timeline original não é alterada, e o áudio da câmera não é
apagado, só desativado.
"""
import array
import bisect
import cmath
import datetime
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unicodedata
from operator import add, mul, sub

VERSAO = "1.0"
PASTA_TRABALHO = os.path.expanduser("~/Movies/VM40_SINCRONIA")
VIDEO_EXT = (".mp4", ".mov", ".mxf", ".m4v", ".mts", ".avi", ".braw", ".crm", ".r3d")
ENV_RATE = 20.0            # envelope da passada grosseira (amostras por segundo)
LIMIAR_SUBFRAME = 0.005    # resto sub-frame acima disso gera cópia recortada (s)
LIMIAR_DERIVA = 0.005      # deriva acima disso no trecho usado vira pendência (s)
FOLGA_COPIA = 2.0          # sobra antes e depois de cada cópia recortada (s)
README_API = [
    "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/README.txt",
    r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting\README.txt",
    "/opt/resolve/Developer/Scripting/README.txt",
]
METODOS_API = ["DuplicateTimeline", "AppendToTimeline", "recordFrame", "trackIndex", "AddTrack",
               "SetTrackName", "SetTrackEnable", "GetIsTrackEnabled", "SetClipEnabled", "DeleteClips",
               "GetSourceStartFrame", "GetSourceStartTime", "GetLinkedItems", "GetTrackTypeAndIndex",
               "GetItemListInTrack", "GetTrackSubType"]

_LOG = []


def log(*a):
    s = " ".join(str(x) for x in a)
    _LOG.append(s)
    print("[VM40]", s)
    sys.stdout.flush()


class Erro(Exception):
    pass


# ----------------------------------------------------------------------------- utilidades

def fps_exato(v):
    """'29.97' -> 30000/1001. Sem isso, 1 hora em 29.97 erraria 36 ms."""
    try:
        x = float(re.findall(r"\d+(?:\.\d+)?", str(v))[0])
    except (IndexError, ValueError):
        return None
    for nom in (24, 30, 48, 60, 96, 120, 240):
        if abs(x - nom * 1000.0 / 1001) < 0.006:
            return nom * 1000.0 / 1001
    return x


def hms(seg, casas=3):
    if seg is None:
        return "-"
    sinal = "-" if seg < 0 else ""
    seg = abs(seg)
    h, r = divmod(seg, 3600)
    m, s = divmod(r, 60)
    return "%s%d:%02d:%0*.*f" % (sinal, h, m, 3 + casas if casas else 2, casas, s)


def tc_de_frames(fr, fps_nominal, drop=False):
    fr = int(fr)
    n = int(round(fps_nominal))
    if drop and n in (30, 60):
        d = 2 * n // 30
        por10 = n * 600 - d * 9
        q, r = divmod(fr, por10)
        fr += d * 9 * q + (d * ((r - d) // (n * 60 - d)) if r > d else 0)
    h, r = divmod(fr, n * 3600)
    m, r = divmod(r, n * 60)
    s, f = divmod(r, n)
    return "%02d:%02d:%02d%s%02d" % (h % 24, m, s, ";" if drop else ":", f)


def frames_de_tc(tc, fps):
    """'10:00:00:00' (ou ';' drop-frame) -> número de frames."""
    m = re.match(r"\s*(\d+):(\d+):(\d+)([:;.,])(\d+)", str(tc or ""))
    if not m:
        return 0
    h, mi, se, sep, fr = int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4), int(m.group(5))
    n = int(round(fps or 30))
    total = ((h * 60 + mi) * 60 + se) * n + fr
    if sep in ";.," and n in (30, 60):
        d = 2 * n // 30
        minutos = h * 60 + mi
        total -= d * (minutos - minutos // 10)
    return total


def salvar_json(caminho, obj):
    os.makedirs(os.path.dirname(caminho), exist_ok=True)
    tmp = caminho + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1, default=str)
    os.replace(tmp, caminho)


def ler_json(caminho):
    with open(caminho, encoding="utf-8") as f:
        return json.load(f)


def nome_seguro(s):
    return re.sub(r"[^\w\-. ()\[\]+]", "_", s, flags=re.UNICODE).strip() or "sem_nome"


def mediana(v):
    v = sorted(v)
    n = len(v)
    if not n:
        return None
    return v[n // 2] if n % 2 else 0.5 * (v[n // 2 - 1] + v[n // 2])


def nfc(p):
    return unicodedata.normalize("NFC", p) if isinstance(p, str) else p


def dentro(caminho, pasta):
    caminho, pasta = os.path.abspath(caminho), os.path.abspath(pasta)
    return caminho == pasta or caminho.startswith(pasta.rstrip(os.sep) + os.sep)


# ----------------------------------------------------------------------------- leitura de PCM

class Layout:
    """Como as amostras estão guardadas. Para correlação basta 16 bits de precisão:
    dos inteiros de 24/32 bits pegamos só os 2 bytes mais significativos, por fatiamento
    de bytes (rápido em Python puro). Float é lido inteiro."""

    def __init__(self, tipo, bits, big, canais, bpf):
        self.tipo, self.bits, self.big, self.canais, self.bpf = tipo, bits, big, canais, bpf
        self.bps = bits // 8
        if tipo == "float":
            self.tc = "f" if bits == 32 else "d"
            faixas = list(range(self.bps))
            self.lanes = faixas[::-1] if big else faixas
            self.escala = 1.0
        elif self.bps == 1:
            self.tc, self.lanes, self.escala = "b", [0], 1 / 128.0
        else:
            self.tc = "h"
            self.lanes = [1, 0] if big else [self.bps - 2, self.bps - 1]
            self.escala = 1 / 32768.0
        if self.bps * canais > bpf:
            raise Erro("layout PCM incoerente (%d bits x %d canais > %d bytes por frame)" % (bits, canais, bpf))

    def descricao(self):
        return "%s %d bits%s" % ("float" if self.tipo == "float" else "PCM", self.bits,
                                 " BE" if self.big and self.bps > 1 else "")

    def extrair(self, buf, m, passo, canal):
        """m amostras do canal, começando no frame 0 de buf, uma a cada `passo` bytes."""
        L = len(self.lanes)
        out = bytearray(L * m)
        o = canal * self.bps
        for j, lane in enumerate(self.lanes):
            out[j::L] = buf[o + lane::passo][:m]
        if self.tipo == "uint8":
            out = out.translate(bytes(range(128, 256)) + bytes(range(0, 128)))
        a = array.array(self.tc)
        a.frombytes(bytes(out))
        if sys.byteorder != "little":
            a.byteswap()
        return a


class Fonte:
    """Áudio PCM em arquivo, lido em trechos contíguos (runs) sem carregar tudo na memória."""
    caminho = None
    sr = 48000
    canais = 1
    frames = 0
    layout = None
    runs = ()          # (offset no arquivo, frame inicial, n frames)
    a_off = 0.0        # tempo da amostra 0 em relação ao frame 0 do vídeo (s)

    def duracao(self):
        return self.frames / float(self.sr)

    def _runs_entre(self, ini, fim):
        starts = self._starts if hasattr(self, "_starts") else None
        if starts is None:
            self._starts = starts = [r[1] for r in self.runs]
        i = max(0, bisect.bisect_right(starts, ini) - 1)
        while i < len(self.runs):
            off, f0, n = self.runs[i]
            if f0 >= fim:
                break
            if f0 + n > ini:
                yield off, f0, n
            i += 1

    def _blocos(self, ini, fim, k):
        """Gera (frame do 1º selecionado, m, buffer) para frames ini, ini+k, ... < fim."""
        bpf = self.layout.bpf
        with open(self.caminho, "rb") as f:
            for off, f0, n in self._runs_entre(ini, fim):
                a, b = max(ini, f0), min(fim, f0 + n)
                primeiro = a + ((ini - a) % k)
                if primeiro >= b:
                    continue
                pos, falta = 0, b - primeiro
                # runs grandes (WAV) em pedaços de ~8 MB
                lote = max(k, (8 << 20) // bpf // k * k)
                while falta > 0:
                    nf = min(lote, falta)
                    f.seek(off + (primeiro - f0 + pos) * bpf)
                    buf = f.read(nf * bpf)
                    mm = (min(nf, len(buf) // bpf) + k - 1) // k
                    if mm <= 0:
                        break
                    yield primeiro + pos, mm, buf
                    pos += nf
                    falta -= nf

    def ler(self, ini, n, canais=None, k=1):
        """Amostras (float, canais somados) dos frames ini, ini+k, ... < ini+n."""
        ini = int(ini)
        fim = min(self.frames, ini + int(n))
        canais = list(range(self.canais)) if canais is None else canais
        lay = self.layout
        out = []
        pre = 0
        if ini < 0:   # antes do início do arquivo: silêncio
            pre = (min(0, fim) - ini + k - 1) // k
            ini = ini + pre * k
        for _, m, buf in self._blocos(max(ini, 0), fim, k) if fim > ini else ():
            acc = None
            for c in canais:
                a = lay.extrair(buf, m, k * lay.bpf, c)
                acc = a if acc is None else list(map(add, acc, a))
            out.extend(acc)
        esc = lay.escala
        if esc != 1.0:
            out = [v * esc for v in out]
        else:
            out = list(out)
        return [0.0] * pre + out

    def energias(self, taxa, t0=0.0, dur=None, canais=None, k=None):
        """Energia média por bloco de 1/taxa s (blocos por tempo, valem para qualquer sr)."""
        sr = self.sr
        if k is None:
            k = max(1, int(round(sr / 6000.0)))
        canais = list(range(self.canais)) if canais is None else canais
        s0 = max(0, int(round(t0 * sr)))
        s1 = self.frames if dur is None else min(self.frames, int(round((t0 + dur) * sr)))
        spb = sr / float(taxa)
        nb = max(0, int((s1 - s0) / spb))
        acc = [0.0] * nb
        cnt = [0] * nb
        if nb == 0:
            return [], []
        lay = self.layout
        s1 = min(s1, s0 + int(math.ceil(nb * spb)))
        for primeiro, m, buf in self._blocos(s0, s1, k):
            arrs = [lay.extrair(buf, m, k * lay.bpf, c) for c in canais]
            i = 0
            while i < m:
                F = primeiro + i * k
                blk = int((F - s0) / spb)
                if blk >= nb:
                    break
                fim_blk = s0 + int(math.ceil((blk + 1) * spb))
                j = min(m, i + max(1, -(-(fim_blk - F) // k)))
                e = 0.0
                for a in arrs:
                    seg = a[i:j]
                    e += sum(map(mul, seg, seg))
                acc[blk] += e
                cnt[blk] += (j - i)
                i = j
        esc2 = lay.escala ** 2
        return [acc[i] * esc2 / cnt[i] if cnt[i] else None for i in range(nb)], cnt


class FonteWav(Fonte):
    def __init__(self, caminho, info=None):
        self.caminho = caminho
        self.info = info or ler_wav(caminho)
        i = self.info
        if i.get("erro"):
            raise Erro(i["erro"])
        self.sr, self.canais, self.frames = i["sr"], i["canais"], i["frames"]
        self.layout = Layout(i["tipo"], i["bits"], False, i["canais"], i["block_align"])
        self.runs = [(i["data_off"], 0, i["frames"])]


def _txt(b):
    return b.split(b"\x00")[0].decode("latin-1", "replace").strip()


def ler_wav(caminho):
    """Lê cabeçalho, fmt, bext, iXML e LIST/INFO de um WAV/BWF/RF64 sem ler o áudio."""
    r = {"caminho": caminho}
    try:
        tam = os.path.getsize(caminho)
        with open(caminho, "rb") as f:
            cab = f.read(12)
            if len(cab) < 12 or cab[8:12] != b"WAVE" or cab[:4] not in (b"RIFF", b"RF64", b"BW64"):
                r["erro"] = "não é WAV"
                return r
            ds64 = None
            pos = 12
            while pos + 8 <= tam:
                f.seek(pos)
                h = f.read(8)
                if len(h) < 8:
                    break
                cid, csz = h[:4], struct.unpack("<I", h[4:])[0]
                corpo = pos + 8
                if cid == b"ds64":
                    d = f.read(min(csz, 28))
                    ds64 = struct.unpack("<QQQ", d[:24])
                elif cid == b"fmt ":
                    d = f.read(min(csz, 40))
                    tag, ch, sr, _, ba, bits = struct.unpack("<HHIIHH", d[:16])
                    if tag == 0xFFFE and len(d) >= 26:
                        tag = struct.unpack("<H", d[24:26])[0]
                    r.update(fmt_tag=tag, canais=ch, sr=sr, block_align=ba, bits=bits)
                    r["tipo"] = {1: ("uint8" if bits == 8 else "int"), 3: "float"}.get(tag)
                elif cid == b"bext":
                    d = f.read(min(csz, 602))
                    if len(d) >= 346:
                        b = {"descricao": _txt(d[0:256]), "originador": _txt(d[256:288]),
                             "ref_originador": _txt(d[288:320]), "data": _txt(d[320:330]),
                             "hora": _txt(d[330:338])}
                        lo, hi = struct.unpack("<II", d[338:346])
                        b["time_reference"] = lo + (hi << 32)
                        r["bext"] = b
                elif cid == b"iXML":
                    x = f.read(min(csz, 1 << 20)).decode("utf-8", "replace")
                    tags = {}
                    for k, v in re.findall(r"<([A-Z][A-Z0-9_]*)>([^<>]{0,200})</\1>", x):
                        tags.setdefault(k, v.strip())
                    r["ixml"] = tags
                elif cid == b"LIST":
                    d = f.read(min(csz, 1 << 16))
                    if d[:4] == b"INFO":
                        info, p = {}, 4
                        while p + 8 <= len(d):
                            sid, ssz = d[p:p + 4], struct.unpack("<I", d[p + 4:p + 8])[0]
                            info[sid.decode("latin-1")] = _txt(d[p + 8:p + 8 + ssz])
                            p += 8 + ssz + (ssz & 1)
                        r["info"] = info
                elif cid == b"data":
                    if csz == 0xFFFFFFFF and ds64:
                        csz = ds64[1]
                    csz = min(csz, tam - corpo)
                    r["data_off"], r["data_size"] = corpo, csz
                pos = corpo + csz + (csz & 1)
    except OSError as e:
        r["erro"] = "não consegui ler: %s" % e
        return r
    if "data_off" not in r or "sr" not in r:
        r["erro"] = "WAV sem fmt ou data"
        return r
    if not r.get("tipo") or r["bits"] % 8 or r["bits"] > 64:
        r["erro"] = "formato não suportado (tag %s, %s bits)" % (r.get("fmt_tag"), r.get("bits"))
        return r
    r["frames"] = r["data_size"] // r["block_align"]
    r["duracao"] = r["frames"] / float(r["sr"])
    return r


def inicio_wav(info):
    """Horário de início pelo BWF (data + TimeReference, ou data + hora)."""
    b = info.get("bext") or {}
    data = re.findall(r"\d+", b.get("data", ""))
    hora = re.findall(r"\d+", b.get("hora", ""))
    tr = b.get("time_reference")
    base = None
    if len(data) >= 3:
        try:
            base = datetime.datetime(int(data[0]), int(data[1]), int(data[2]))
        except ValueError:
            base = None
    if base is not None and tr and info.get("sr"):
        return base + datetime.timedelta(seconds=tr / float(info["sr"])), "BWF data+TimeReference"
    if base is not None and len(hora) >= 3:
        try:
            return base.replace(hour=int(hora[0]), minute=int(hora[1]), second=int(hora[2])), "BWF data+hora"
        except ValueError:
            pass
    return None, None


# ----------------------------------------------------------------------------- MP4 / MOV

_CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"dinf", b"udta", b"wave"}


def _caixas(buf, ini, fim):
    p = ini
    while p + 8 <= fim:
        tam, tipo = struct.unpack(">I4s", buf[p:p + 8])
        cab = 8
        if tam == 1:
            tam = struct.unpack(">Q", buf[p + 8:p + 16])[0]
            cab = 16
        elif tam == 0:
            tam = fim - p
        if tam < cab or p + tam > fim:
            break
        yield tipo, p, tam, cab
        p += tam


def _folhas(buf, ini, fim, out):
    for tipo, p, tam, cab in _caixas(buf, ini, fim):
        if tipo in _CONTAINERS:
            _folhas(buf, p + cab, p + tam, out)
        elif tipo not in out:
            out[tipo] = (p + cab, p + tam)
    return out


def _caixa_plausivel(buf, p, fim):
    if p + 8 > fim:
        return False
    tam = struct.unpack(">I", buf[p:p + 4])[0]
    t = buf[p + 4:p + 8]
    return 8 <= tam <= fim - p and all(32 <= c < 127 for c in t)


def _entrada_som(buf, ini, fim):
    """Lê a 1ª sample entry de áudio (QuickTime v0/v1/v2 e ISO, com filhos wave/enda/pcmC)."""
    tam, fourcc = struct.unpack(">I4s", buf[ini:ini + 8])
    e = ini + 8
    fim_e = min(fim, ini + tam)
    ver = struct.unpack(">H", buf[e + 8:e + 10])[0]
    canais, bits, _, _, sr_fix = struct.unpack(">HHhHI", buf[e + 16:e + 28])
    d = {"fourcc": fourcc.decode("latin-1"), "versao": ver, "canais": canais, "bits": bits,
         "sr": sr_fix >> 16}
    filhos = e + 28
    if ver == 1 and fourcc not in (b"ipcm", b"fpcm"):
        _, bpp, bpf, _ = struct.unpack(">IIII", buf[e + 28:e + 44])
        d["bpf"] = bpf
        filhos = e + 44
    elif ver == 2:
        _, sr, nch, _, bpc, flags, bpp, fpp = struct.unpack(">IdIIIIII", buf[e + 28:e + 64])
        d.update(sr=int(round(sr)), canais=nch, bits=bpc, flags=flags)
        if fpp:
            d["bpf"] = bpp // fpp
        filhos = e + 64
    if not _caixa_plausivel(buf, filhos, fim_e):
        for alt in (e + 28, e + 44, e + 64):
            if _caixa_plausivel(buf, alt, fim_e):
                filhos = alt
                break
    sub = _folhas(buf, filhos, fim_e, {}) if _caixa_plausivel(buf, filhos, fim_e) else {}
    if b"enda" in sub:
        a, _ = sub[b"enda"]
        d["little"] = bool(struct.unpack(">H", buf[a:a + 2])[0])
    if b"pcmC" in sub:
        a, _ = sub[b"pcmC"]
        d["little"] = bool(buf[a + 4] & 1)
        d["bits"] = buf[a + 5]
    if b"srat" in sub:
        a, _ = sub[b"srat"]
        d["sr"] = struct.unpack(">I", buf[a + 4:a + 8])[0]
    return d


def _layout_mp4(d):
    fcc, ch = d["fourcc"], d["canais"]
    little = d.get("little")
    bits = d["bits"]
    if fcc == "sowt":
        tipo, big = "int", False
    elif fcc == "twos":
        tipo, big = "int", True
    elif fcc in ("in24", "in32"):
        tipo, big, bits = "int", not little, int(fcc[2:])
    elif fcc in ("fl32", "fl64"):
        tipo, big, bits = "float", not little, int(fcc[2:])
    elif fcc == "lpcm":
        fl = d.get("flags", 0)
        tipo = "float" if fl & 1 else ("int" if (fl & 4 or bits > 8) else "uint8")
        big = bool(fl & 2)
    elif fcc in ("ipcm", "fpcm"):
        tipo, big = ("float" if fcc == "fpcm" else "int"), not little
    elif fcc == "raw ":
        tipo, big, bits = "uint8", False, 8
    else:
        return None
    if tipo == "int" and bits == 8 and fcc != "twos":
        tipo = "uint8"
    bpf = d.get("bpf") or ch * bits // 8
    if bpf and ch and bpf * 8 // ch != bits and bpf % ch == 0 and d.get("bpf"):
        bits = bpf * 8 // ch
    return Layout(tipo, bits, big, ch, bpf)


def _u(buf, a, fmt):
    return struct.unpack(fmt, buf[a:a + struct.calcsize(fmt)])


def ler_mp4(caminho):
    """Metadados e tabela de amostras do áudio de um MP4/MOV."""
    r = {"caminho": caminho}
    tam = os.path.getsize(caminho)
    moov = None
    extras = []
    with open(caminho, "rb") as f:
        p = 0
        while p + 8 <= tam:
            f.seek(p)
            h = f.read(16)
            if len(h) < 8:
                break
            t, tipo = struct.unpack(">I4s", h[:8])
            if t == 1:
                t = struct.unpack(">Q", h[8:16])[0]
            elif t == 0:
                t = tam - p
            if t < 8:
                break
            if tipo == b"moov":
                f.seek(p)
                moov = f.read(t)
            elif tipo in (b"uuid", b"meta", b"udta") and t < (4 << 20):
                f.seek(p)
                extras.append(f.read(t))
            p += t
    if moov is None:
        raise Erro("MP4/MOV sem moov (arquivo incompleto?)")
    mv = _folhas(moov, 8, len(moov), {})
    if b"mvhd" in mv:
        a, _ = mv[b"mvhd"]
        if moov[a] == 1:
            ct, _, ts, du = _u(moov, a + 4, ">QQIQ")
        else:
            ct, _, ts, du = _u(moov, a + 4, ">IIII")
        r["mvhd_timescale"], r["duracao"] = ts, du / float(ts or 1)
        if ct:
            r["criacao_mvhd_utc"] = (datetime.datetime(1904, 1, 1) + datetime.timedelta(seconds=ct)).isoformat()
    trilhas = []
    for tipo, p0, t, cab in _caixas(moov, 8, len(moov)):
        if tipo == b"trak":
            trilhas.append(_folhas(moov, p0 + cab, p0 + t, {}))
    texto = b" ".join([moov] + extras)
    alvo = None
    inicio = {}
    for tr in trilhas:
        if b"hdlr" not in tr or b"mdhd" not in tr:
            continue
        a, _ = tr[b"hdlr"]
        hdlr = moov[a + 8:a + 12]
        a, _ = tr[b"mdhd"]
        if moov[a] == 1:
            mts, mdu = _u(moov, a + 20, ">IQ")
        else:
            mts, mdu = _u(moov, a + 12, ">II")
        # instante (s) em que a amostra/frame 0 da mídia é apresentado. Vídeo: o 1º frame
        # exibido é o zero (o media_time do vídeo só compensa B-frames). Áudio: media_time
        # positivo pula amostras (priming de AAC).
        vazio, mt0 = 0.0, 0
        if b"elst" in tr:
            a, _ = tr[b"elst"]
            ver = moov[a]
            n = _u(moov, a + 4, ">I")[0]
            q = a + 8
            for _ in range(n):
                if ver == 1:
                    sd, mt, _ = _u(moov, q, ">QqI")
                    q += 20
                else:
                    sd, mt, _ = _u(moov, q, ">IiI")
                    q += 12
                if mt == -1:
                    vazio += sd / float(r.get("mvhd_timescale") or 1)
                    continue
                mt0 = mt
                break
        edit = vazio if hdlr == b"vide" else vazio - mt0 / float(mts or 1)
        inicio.setdefault(hdlr, edit)
        if hdlr == b"tmcd" and b"stsd" in tr and b"stco" in tr:  # (co64 é raro em tmcd)
            try:
                a, _ = tr[b"stsd"]
                e = a + 8 + 8
                flags, ts, fd, nf = _u(moov, e + 12, ">IIIB")
                c = tr[b"stco"][0]
                off = _u(moov, c + 8, ">I")[0]
                with open(caminho, "rb") as f:
                    f.seek(off)
                    fr = struct.unpack(">I", f.read(4))[0]
                r["tc_inicio"] = tc_de_frames(fr, nf or ts / float(fd), bool(flags & 1))
            except (struct.error, OSError, ZeroDivisionError):
                pass
        if hdlr == b"soun" and alvo is None:
            alvo = (tr, mts, mdu)
    m = re.search(rb'CreationDate\s+value="([^"]+)"', texto)
    if m:
        r["criacao_xml"] = m.group(1).decode("latin-1")
    m = re.search(rb'modelName="([^"]+)"', texto)
    if m:
        r["modelo"] = m.group(1).decode("latin-1")
    if alvo is None:
        r["audio"] = None
        return r
    tr, mts, mdu = alvo
    a, b = tr[b"stsd"]
    d = _entrada_som(moov, a + 8, b)
    if not d.get("sr"):
        d["sr"] = mts
    r["audio"] = d
    r["a_off"] = inicio.get(b"soun", 0.0) - inicio.get(b"vide", 0.0)
    lay = _layout_mp4(d)
    if lay is None:
        r["audio_suportado"] = False
        return r
    r["audio_suportado"] = True
    # tabela de pedaços
    if b"stco" in tr:
        a, _ = tr[b"stco"]
        n = _u(moov, a + 4, ">I")[0]
        offs = list(struct.unpack(">%dI" % n, moov[a + 8:a + 8 + 4 * n]))
    elif b"co64" in tr:
        a, _ = tr[b"co64"]
        n = _u(moov, a + 4, ">I")[0]
        offs = list(struct.unpack(">%dQ" % n, moov[a + 8:a + 8 + 8 * n]))
    else:
        raise Erro("áudio sem stco/co64")
    a, _ = tr[b"stsc"]
    n = _u(moov, a + 4, ">I")[0]
    stsc = [struct.unpack(">III", moov[a + 8 + 12 * i:a + 20 + 12 * i]) for i in range(n)]
    a, _ = tr[b"stsz"]
    ssz, scount = _u(moov, a + 4, ">II")
    tams = None
    if ssz == 0:
        tams = struct.unpack(">%dI" % scount, moov[a + 12:a + 12 + 4 * scount])
    spc = [0] * len(offs)
    for i, (fc, n_s, _) in enumerate(stsc):
        ult = stsc[i + 1][0] - 1 if i + 1 < len(stsc) else len(offs)
        for c in range(fc, ult + 1):
            if 0 < c <= len(offs):
                spc[c - 1] = n_s
    runs = []
    fr = 0
    si = 0
    for off, n_s in zip(offs, spc):
        if ssz == 1:
            nfr = n_s
        elif ssz:
            nfr = n_s * ssz // lay.bpf
        else:
            nfr = sum(tams[si:si + n_s]) // lay.bpf
        si += n_s
        if nfr > 0:
            runs.append((off, fr, nfr))
            fr += nfr
    r["_runs"] = runs
    r["_layout"] = lay
    r["audio_frames"] = fr
    esperado = mdu * d["sr"] / float(mts or d["sr"])
    if esperado and abs(fr - esperado) > 0.01 * esperado + d["sr"]:
        r["aviso"] = "tabela de áudio com %d frames, mdhd diz %.0f" % (fr, esperado)
    return r


class FonteMp4(Fonte):
    def __init__(self, caminho, meta=None):
        self.caminho = caminho
        meta = meta or ler_mp4(caminho)
        if not meta.get("audio_suportado"):
            raise Erro("áudio %s não é PCM" % ((meta.get("audio") or {}).get("fourcc", "ausente")))
        self.meta = meta
        self.layout = meta["_layout"]
        self.sr = meta["audio"]["sr"]
        self.canais = self.layout.canais
        self.runs = meta["_runs"]
        self.frames = meta["audio_frames"]
        self.a_off = meta.get("a_off", 0.0)


def _decodificar_externo(caminho, pasta_tmp):
    """Áudio comprimido: usa ffmpeg ou afconvert SE já estiverem instalados. Nunca instala."""
    destino = os.path.join(pasta_tmp, hashlib.sha1(caminho.encode()).hexdigest()[:12] + ".wav")
    if os.path.exists(destino):
        return destino, "cache"
    ff = shutil.which("ffmpeg")
    if ff:
        cmd = [ff, "-v", "error", "-nostdin", "-i", caminho, "-map", "0:a:0", "-vn", "-c:a", "pcm_f32le", "-y", destino]
        if subprocess.call(cmd) == 0:
            return destino, "ffmpeg"
    af = shutil.which("afconvert")
    if af:
        if subprocess.call([af, "-f", "WAVE", "-d", "LEF32", caminho, destino]) == 0:
            return destino, "afconvert"
    raise Erro("áudio comprimido e não há ffmpeg nem afconvert que leia este arquivo "
               "(pergunte antes de instalar ffmpeg)")


_CACHE_FONTES = {}


def abrir_camera(caminho, pasta_tmp):
    if caminho in _CACHE_FONTES:
        return _CACHE_FONTES[caminho]
    meta = {}
    if caminho.lower().endswith((".mp4", ".mov", ".m4v")):
        meta = ler_mp4(caminho)
        if meta.get("audio_suportado"):
            fonte = FonteMp4(caminho, meta)
            _CACHE_FONTES[caminho] = (fonte, meta)
            return fonte, meta
        if meta.get("audio") is None:
            raise Erro("arquivo de câmera sem áudio")
    wav, via = _decodificar_externo(caminho, pasta_tmp)
    fonte = FonteWav(wav)
    fonte.a_off = 0.0
    meta["decodificado_por"] = via
    _CACHE_FONTES[caminho] = (fonte, meta)
    return fonte, meta


def abrir_wav(caminho):
    if caminho not in _CACHE_FONTES:
        _CACHE_FONTES[caminho] = (FonteWav(caminho), None)
    return _CACHE_FONTES[caminho][0]


def sony_xml(caminho):
    """Lê o XML lateral da Sony (<nome>M01.XML), se existir. Só leitura."""
    pasta, nome = os.path.split(caminho)
    base = os.path.splitext(nome)[0].lower()
    try:
        for n in os.listdir(pasta):
            if n.lower() in (base + "m01.xml", base + ".xml"):
                with open(os.path.join(pasta, n), "rb") as f:
                    x = f.read(1 << 20)
                m = re.search(rb'CreationDate\s+value="([^"]+)"', x)
                if m:
                    return m.group(1).decode("latin-1")
    except OSError:
        pass
    return None


def hora_local(iso):
    """'2026-11-07T10:21:33-03:00' -> datetime local ingênuo (descarta o fuso)."""
    if not iso:
        return None
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)", iso)
    if not m:
        return None
    return datetime.datetime(*[int(x) for x in m.groups()])


# ----------------------------------------------------------------------------- correlação

def _fft(a, inversa=False):
    """FFT radix-2 em Python puro, vetorizada por fatias (map em C)."""
    n = len(a)
    a = list(a)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j |= bit
        if i < j:
            a[i], a[j] = a[j], a[i]
    sinal = 1.0 if inversa else -1.0
    h = 1
    while h < n:
        passo = 2 * h
        tw = [cmath.rect(1.0, sinal * math.pi * k / h) for k in range(h)]
        if h >= n // passo:
            for s in range(0, n, passo):
                lo = a[s:s + h]
                t = list(map(mul, a[s + h:s + passo], tw))
                a[s:s + h] = list(map(add, lo, t))
                a[s + h:s + passo] = list(map(sub, lo, t))
        else:
            for k in range(h):
                w = tw[k]
                lo = a[k::passo]
                t = [x * w for x in a[k + h::passo]]
                a[k::passo] = list(map(add, lo, t))
                a[k + h::passo] = list(map(sub, lo, t))
        h = passo
    if inversa:
        a = [x / n for x in a]
    return a


def xcorr_fft(w, c):
    """r[k] = sum_n w[n+k]·c[n]; devolve (r, N) com lags negativos no fim (N-k)."""
    N = 1
    while N < len(w) + len(c):
        N *= 2
    z = [complex(x, 0.0) for x in w] + [0j] * (N - len(w))
    for i, y in enumerate(c):
        z[i] += complex(0.0, y)
    Z = _fft(z)
    P = []
    for k in range(N):
        a, b = Z[k], Z[-k % N].conjugate()
        W = (a + b) * 0.5
        C = (a - b) * -0.5j
        P.append(W * C.conjugate())
    r = _fft(P, inversa=True)
    return [x.real for x in r], N


def preparar_envelope(e):
    """log-energia, piso no percentil 20, tira a média móvel de 3 s, normaliza."""
    v = [math.log10(x + 1e-12) if x is not None else None for x in e]
    validos = sorted(x for x in v if x is not None)
    if len(validos) < 10:
        return None
    piso = validos[len(validos) // 5]
    v = [piso if (x is None or x < piso) else x for x in v]
    janela = max(1, int(3 * ENV_RATE))
    cs = [0.0]
    for x in v:
        cs.append(cs[-1] + x)
    n = len(v)
    out = []
    for i in range(n):
        a, b = max(0, i - janela), min(n, i + janela + 1)
        out.append(v[i] - (cs[b] - cs[a]) / (b - a))
    m = sum(out) / n
    dp = math.sqrt(sum((x - m) ** 2 for x in out) / n)
    if dp < 1e-9:
        return None
    return [(x - m) / dp for x in out]


def grosseira(env_c, env_w, taxa=ENV_RATE):
    """Correlação dos envelopes (cam x wav). d = início da câmera no tempo do wav (s)."""
    Lc, Lw = len(env_c), len(env_w)
    r, N = xcorr_fft(env_w, env_c)
    min_ov = min(min(Lc, Lw), max(15 * taxa, 0.15 * min(Lc, Lw)))
    pontos = []
    for k in range(-(Lc - 1), Lw):
        ov = min(Lc, Lw - k) - max(0, -k)
        if ov < min_ov:
            continue
        s = r[k % N] / ov
        pontos.append((s * math.sqrt(ov), s, k, ov))
    if not pontos:
        return None
    melhor = max(pontos)
    tvals = [p[0] for p in pontos]
    med = mediana(tvals)
    mad = mediana([abs(x - med) for x in tvals]) or 1e-9
    z = (melhor[0] - med) / (1.4826 * mad)
    longe = [p[0] for p in pontos if abs(p[2] - melhor[2]) > 2 * taxa]
    segundo = max(longe) if longe else 0.0
    return {"d": melhor[2] / taxa, "r_env": round(melhor[1], 3), "z": round(z, 1),
            "razao": round(melhor[0] / segundo, 2) if segundo > 0 else 99.0,
            "sobreposicao_s": round(melhor[3] / taxa, 1)}


def _corr_direta(c, w, lags, w0):
    """Correlação normalizada de c contra w para cada lag (w0 = índice de w para lag 0)."""
    n = len(c)
    ec = sum(map(mul, c, c)) or 1e-30
    cs = [0.0]
    for x in w:
        cs.append(cs[-1] + x * x)
    out = []
    for lag in lags:
        a = w0 + lag
        if a < 0 or a + n > len(w):
            out.append(0.0)
            continue
        num = sum(map(mul, c, w[a:a + n]))
        out.append(num / math.sqrt(ec * ((cs[a + n] - cs[a]) or 1e-30)))
    return out


def _reamostrar(x, fator):
    """Interpolação linear simples (só para trechos curtos, sr diferentes)."""
    n = int(len(x) / fator)
    out = []
    for i in range(n):
        p = i * fator
        j = int(p)
        fr = p - j
        out.append(x[j] * (1 - fr) + (x[j + 1] if j + 1 < len(x) else x[j]) * fr)
    return out


def media_precisao(cam, wav, wch, d0, t, dur=20.0, busca=0.25):
    """Envelopes de 1 kHz em ~20 s ao redor de t (tempo da câmera): precisão ~1 ms."""
    taxa = 1000.0
    t = max(0.0, min(t, cam.duracao() - dur))
    ec, _ = cam.energias(taxa, t, dur, None, k=2)
    ew, _ = wav.energias(taxa, t + d0 - busca, dur + 2 * busca, wch, k=2)
    if len(ec) < 1000 or len(ew) < len(ec):
        return None
    def norm(e):
        v = [math.log10((x or 0.0) + 1e-12) for x in e]
        piso = sorted(v)[len(v) // 5]
        v = [max(x, piso) for x in v]
        m = sum(v) / len(v)
        return [x - m for x in v]
    c, w = norm(ec), norm(ew)
    off = int(round(busca * taxa))
    lags = list(range(-off, off + 1))
    r = _corr_direta(c, w, lags, off)
    i = max(range(len(r)), key=lambda q: r[q])
    return d0 + lags[i] / taxa, r[i]


def fina(cam, wav, wch, d1, t, dur=0.5, busca=0.006):
    """Correlação da forma de onda (1ª diferença) na taxa cheia: precisão de amostra.
    t e d1 em tempo do áudio da câmera (amostra 0 = 0 s)."""
    sr = cam.sr
    n = int(dur * sr)
    i0 = int(round(t * sr))
    c = cam.ler(i0, n + 1)
    if len(c) < n + 1:
        return None
    c = list(map(sub, c[1:], c[:-1]))
    fator = wav.sr / float(sr)
    m = int(round(busca * sr)) + 2
    j0 = int(round((i0 / float(sr) + d1) * wav.sr - m * fator))
    w = wav.ler(j0, int((n + 1 + 2 * m) * fator) + 2, wch)
    if abs(fator - 1.0) > 1e-9:
        w = _reamostrar(w, fator)
    if len(w) < n + 1 + 2 * m:
        return None
    w = list(map(sub, w[1:], w[:-1]))
    lags = list(range(-m + 1, m))
    r = _corr_direta(c, w, lags, m)
    i = max(range(len(r)), key=lambda q: abs(r[q]))
    d = j0 / float(wav.sr) + (m + lags[i]) / float(sr) - i0 / float(sr)
    return {"d": d, "r": r[i]}


def _zlog(e):
    v = [math.log10(x + 1e-12) if x is not None else None for x in e]
    ok = [x for x in v if x is not None]
    if not ok:
        return [0.0] * len(v)
    m = sum(ok) / len(ok)
    dp = math.sqrt(sum((x - m) ** 2 for x in ok) / len(ok)) or 1.0
    return [((x if x is not None else m) - m) / dp for x in v]


def pontos_de_fala(zc, zw, k0, ini, fim, n):
    """n instantes (s), um por fatia de [ini, fim], onde câmera E VM40 têm fala
    (o falante deste transmissor está falando e a câmera ouve)."""
    pts = []
    larg = (fim - ini) / float(n)
    for q in range(n):
        a = max(0, int((ini + q * larg) * ENV_RATE))
        b = min(len(zc), int((ini + (q + 1) * larg) * ENV_RATE), len(zw) - k0)
        cand = [i for i in range(a, b) if 0 <= i + k0 < len(zw)]
        if not cand:
            continue
        i = max(cand, key=lambda x: min(zc[x], zw[x + k0]))
        pts.append(i / ENV_RATE)
    return pts


def _reta_robusta(med, tol=0.001):
    """Reta d(t) com o maior consenso (pares de pontos, tolerância 1 ms) e mínimos quadrados nos que concordam."""
    melhor = [med[0]]
    for i in range(len(med)):
        for j in range(len(med)):
            if j <= i and len(med) > 1:
                continue
            if len(med) > 1:
                (t1, d1), (t2, d2) = med[i][:2], med[j][:2]
                incl = (d2 - d1) / (t2 - t1) if abs(t2 - t1) > 1 else 0.0
            else:
                t1, d1, incl = med[0][0], med[0][1], 0.0
            if abs(incl) > 2e-4:          # mais de 200 ppm não é deriva de relógio
                continue
            ok = [m for m in med if abs(m[1] - (d1 + incl * (m[0] - t1))) <= tol]
            if len(ok) > len(melhor) or (len(ok) == len(melhor) and sum(abs(m[2]) for m in ok) > sum(abs(m[2]) for m in melhor)):
                melhor = ok
    tm = sum(m[0] for m in melhor) / len(melhor)
    dm = sum(m[1] for m in melhor) / len(melhor)
    sxx = sum((m[0] - tm) ** 2 for m in melhor)
    incl = sum((m[0] - tm) * (m[1] - dm) for m in melhor) / sxx if (len(melhor) >= 2 and sxx > 1) else 0.0
    resid = [abs(m[1] - (dm + incl * (m[0] - tm))) for m in melhor]
    return tm, dm, incl, melhor, max(resid)


def medir(cam, e_cam, wav, wch, e_wav, res_g):
    """Refinamento em vários pontos: 1 kHz e depois taxa cheia. Devolve offset, r e deriva."""
    d0 = res_g["d"]
    ini = max(0.0, -d0) + 1.0
    fim = min(cam.duracao(), wav.duracao() - d0) - 1.0
    if fim - ini < 3:
        return None
    n = max(4, min(8, int((fim - ini) / 15.0)))
    pts = pontos_de_fala(_zlog(e_cam), _zlog(e_wav), int(round(d0 * ENV_RATE)), ini, fim, n)
    medidas = []
    for t in pts:
        tc = max(ini, min(t - 10.0, fim - 20.0))
        mm = media_precisao(cam, wav, wch, d0, tc, dur=min(20.0, fim - ini))
        if not mm:
            continue
        f = fina(cam, wav, wch, mm[0], max(ini, min(t - 0.25, fim - 0.5)))
        if not f:
            continue
        medidas.append((t, f["d"], f["r"], mm[1]))
    if not medidas:
        return None
    tm, dm, incl, bons, resid = _reta_robusta(medidas)
    return {"d": dm, "t_ref": tm, "inclinacao": incl, "pontos": len(medidas), "concordam": len(bons),
            "r_fina": round(mediana([abs(m[2]) for m in bons]), 3),
            "polaridade": "invertida" if mediana([m[2] for m in bons]) < 0 else "normal",
            "resid_max_ms": round(1000 * resid, 2), "medidas": medidas}


def classificar(g, f):
    if not g or not f:
        return "SEM", "sem pico de correlação"
    frac = f["concordam"] / float(f["pontos"])
    if g["z"] >= 8 and f["r_fina"] >= 0.15 and f["concordam"] >= 3 and frac >= 0.75:
        return "ALTA", ""
    if g["z"] >= 5 and f["r_fina"] >= 0.08 and f["concordam"] >= 2 and frac >= 0.5:
        return "MEDIA", "" if frac >= 0.75 else "%d de %d pontos concordam" % (f["concordam"], f["pontos"])
    if g["z"] >= 4 and f["concordam"] >= 2:
        return "BAIXA", "pico fraco ou pontos discordantes (%d de %d)" % (f["concordam"], f["pontos"])
    return "SEM", "pico não se destaca do ruído"


# ----------------------------------------------------------------------------- passo 1: SSD

def volumes_externos():
    vols = []
    if os.path.isdir("/Volumes"):
        for n in sorted(os.listdir("/Volumes")):
            p = os.path.join("/Volumes", n)
            if n.startswith(".") or n in ("Macintosh HD", "Macintosh HD - Data", "Recovery", "Preboot"):
                continue
            if os.path.islink(p) and os.path.realpath(p) == "/":
                continue
            if os.path.isdir(p):
                vols.append(p)
    return vols


def _ignorar_nome(n):
    return n.startswith(".") or n.startswith("._") or n in ("$RECYCLE.BIN", "System Volume Information")


def tx_provavel(caminho):
    pasta = os.path.basename(os.path.dirname(caminho))
    nome = os.path.splitext(os.path.basename(caminho))[0]
    for s in (nome, pasta):
        m = re.search(r"(?i)(?:^|[^A-Z])(TX|MIC|CH|TRANSMISSOR)[ _\-]?([0-9]{1,2}|[AB])(?![0-9A-Z])", s)
        if m:
            return "TX" + m.group(2).upper()
    return None


def inventario(raizes, saida):
    if not raizes:
        raizes = volumes_externos()
        if not raizes:
            raise Erro("nenhum volume externo em /Volumes. Conecte o SSD ou passe o caminho.")
    log("Volumes/raízes:", ", ".join(raizes))
    pastas_vm40, wavs_fora = [], []
    for raiz in raizes:
        for d, subs, arqs in os.walk(raiz):
            subs[:] = sorted(s for s in subs if not _ignorar_nome(s) and not s.startswith("VM40 SINCRONIZADO"))
            if d.count(os.sep) - raiz.count(os.sep) > 8:
                subs[:] = []
            if "vm40" in os.path.basename(d).lower() and not any(dentro(d, p) for p in pastas_vm40):
                pastas_vm40.append(d)
            for a in arqs:
                if a.lower().endswith(".wav") and not _ignorar_nome(a):
                    p = os.path.join(d, a)
                    if not any(dentro(p, q) for q in pastas_vm40):
                        wavs_fora.append(p)
    wavs_fora = [p for p in wavs_fora if not any(dentro(p, q) for q in pastas_vm40)]
    if not pastas_vm40:
        log("Não achei pasta com 'VM40' no nome. Uso todos os WAVs encontrados (%d)." % len(wavs_fora))
    lista = []
    for pasta in pastas_vm40:
        for d, subs, arqs in os.walk(pasta):
            subs[:] = sorted(s for s in subs if not _ignorar_nome(s))
            for a in sorted(arqs):
                if a.lower().endswith(".wav") and not _ignorar_nome(a):
                    lista.append((nfc(os.path.join(d, a)), nfc(pasta)))
    if not pastas_vm40:
        lista = [(nfc(p), nfc(os.path.dirname(p))) for p in wavs_fora]
    wavs = []
    for p, pasta in lista:
        i = ler_wav(p)
        st = os.stat(p)
        ini, via = inicio_wav(i) if not i.get("erro") else (None, None)
        i.update(pasta_vm40=pasta, tamanho=st.st_size, tx=tx_provavel(p),
                 criado=datetime.datetime.fromtimestamp(getattr(st, "st_birthtime", st.st_mtime)).isoformat(),
                 modificado=datetime.datetime.fromtimestamp(st.st_mtime).isoformat(),
                 inicio=ini.isoformat() if ini else None, inicio_via=via)
        if not i.get("erro") and i["canais"] > 1:
            i["canais_iguais"] = canais_parecidos(p, i)
        wavs.append(i)
    # duplicados (mesmo tamanho e mesmo começo e fim de áudio)
    por_tam = {}
    for i in wavs:
        if not i.get("erro"):
            por_tam.setdefault(i["tamanho"], []).append(i)
    for grupo in por_tam.values():
        if len(grupo) > 1:
            assin = {}
            for i in grupo:
                with open(i["caminho"], "rb") as f:
                    f.seek(i["data_off"])
                    h = hashlib.sha1(f.read(1 << 20))
                    f.seek(max(i["data_off"], i["data_off"] + i["data_size"] - (1 << 20)))
                    h.update(f.read(1 << 20))
                assin.setdefault(h.hexdigest(), []).append(i)
            for g in assin.values():
                for i in g[1:]:
                    i["duplicado_de"] = g[0]["caminho"]
    ffprobe = shutil.which("ffprobe")
    inv = {"gerado": datetime.datetime.now().isoformat(), "raizes": raizes, "pastas_vm40": pastas_vm40,
           "ffprobe": bool(ffprobe), "wavs": wavs}
    salvar_json(os.path.join(saida, "1_inventario.json"), inv)
    imprimir_inventario(inv)
    return inv


def canais_parecidos(caminho, info):
    """Estéreo com os dois canais iguais (ou cópia de segurança) vs. dois falantes."""
    try:
        f = FonteWav(caminho, info)
        t = min(60.0, f.duracao())
        e0, _ = f.energias(10.0, 0, t, [0])
        e1, _ = f.energias(10.0, 0, t, [1])
        a = [math.log10((x or 0) + 1e-12) for x in e0]
        b = [math.log10((x or 0) + 1e-12) for x in e1]
        ma, mb = sum(a) / len(a), sum(b) / len(b)
        num = sum((x - ma) * (y - mb) for x, y in zip(a, b))
        den = math.sqrt(sum((x - ma) ** 2 for x in a) * sum((y - mb) ** 2 for y in b)) or 1e-9
        return round(num / den, 3) > 0.9
    except (Erro, OSError, ZeroDivisionError, ValueError):
        return None


def imprimir_inventario(inv):
    print()
    print("PASSO 1 · WAVs do VM40")
    for p in inv["pastas_vm40"]:
        n = sum(1 for w in inv["wavs"] if w.get("pasta_vm40") == p)
        print("  pasta:", p, "(%d WAV)" % n)
    print("  %-46s %9s %6s %3s %-12s %-19s %-5s %s" % ("arquivo", "duração", "sr", "ch", "formato", "início (BWF)", "TX", "obs"))
    for w in inv["wavs"]:
        nome = os.path.relpath(w["caminho"], w.get("pasta_vm40") or "/")
        if w.get("erro"):
            print("  %-46s  ERRO: %s" % (nome[-46:], w["erro"]))
            continue
        fmt = ("float" if w["tipo"] == "float" else "PCM") + " %d" % w["bits"]
        obs = []
        if w.get("duplicado_de"):
            obs.append("duplicado de " + os.path.basename(w["duplicado_de"]))
        if w["canais"] > 1:
            obs.append({True: "canais iguais", False: "canais diferentes (2 falantes?)"}.get(w.get("canais_iguais"), "canais ?"))
        if not w.get("inicio"):
            obs.append("sem horário BWF; criado " + w["criado"][:19])
        print("  %-46s %9s %6d %3d %-12s %-19s %-5s %s" % (nome[-46:], hms(w["duracao"], 1), w["sr"], w["canais"], fmt,
                                                        (w.get("inicio") or "-")[:19], w.get("tx") or "?", "; ".join(obs)))
    txs = sorted(set(w.get("tx") or "?" for w in inv["wavs"] if not w.get("erro")))
    print("  transmissores pelo nome:", ", ".join(txs))
    print()


# ----------------------------------------------------------------------------- passo 2 e 3: Resolve

def conectar_resolve():
    r = globals().get("resolve")
    if r:
        return r
    b = globals().get("bmd")
    if b:
        try:
            r = b.scriptapp("Resolve")
            if r:
                return r
        except Exception:
            pass
    if sys.platform == "darwin":
        os.environ.setdefault("RESOLVE_SCRIPT_API", "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting")
        os.environ.setdefault("RESOLVE_SCRIPT_LIB", "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so")
    elif sys.platform.startswith("win"):
        os.environ.setdefault("RESOLVE_SCRIPT_API", r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting")
        os.environ.setdefault("RESOLVE_SCRIPT_LIB", r"C:\Program Files\Blackmagic Design\DaVinci Resolve\fusionscript.dll")
    else:
        os.environ.setdefault("RESOLVE_SCRIPT_API", "/opt/resolve/Developer/Scripting")
        os.environ.setdefault("RESOLVE_SCRIPT_LIB", "/opt/resolve/libs/Fusion/fusionscript.so")
    mods = os.path.join(os.environ["RESOLVE_SCRIPT_API"], "Modules")
    if mods not in sys.path:
        sys.path.append(mods)
    try:
        import DaVinciResolveScript as dvr
        r = dvr.scriptapp("Resolve")
    except Exception as e:
        r = None
        log("import DaVinciResolveScript falhou:", e)
    if not r:
        raise Erro(
            "Não consegui conectar ao Resolve pela API de scripting.\n"
            "  1. O Resolve precisa estar aberto, com o projeto carregado.\n"
            "  2. Scripting externo pelo Terminal só existe no Resolve Studio, com\n"
            "     Preferences > System > General > External scripting using = Local.\n"
            "  3. Sem isso (ou na versão gratuita), rode esta etapa pelo Console do Resolve:\n"
            "     Workspace > Console > Py3, e cole:\n"
            "       VM40_ARGS = \"timeline\"\n"
            "       exec(open(\"%s\", encoding=\"utf-8\").read())" % os.path.abspath(_este_arquivo()))
    return r


def _este_arquivo():
    return globals().get("__file__") or globals().get("VM40_SCRIPT") or "vm40_sync.py"


def checar_api(resolve):
    info = {}
    try:
        info["versao"] = resolve.GetVersionString()
        info["produto"] = resolve.GetProductName()
    except Exception:
        pass
    texto = None
    for p in README_API:
        if os.path.exists(p):
            with open(p, encoding="utf-8", errors="replace") as f:
                texto = f.read()
            info["readme"] = p
            break
    if texto is None:
        info["readme"] = None
        info["metodos"] = {}
        log("README de scripting não encontrado; sigo testando as chamadas.")
    else:
        info["metodos"] = {m: (m in texto) for m in METODOS_API}
    log("Resolve:", info.get("produto"), info.get("versao"), "| README:", info.get("readme"))
    faltam = [m for m, ok in info.get("metodos", {}).items() if not ok]
    if faltam:
        log("Não aparecem no README desta versão:", ", ".join(faltam))
    return info


def _chamar(obj, metodo, *args):
    try:
        f = getattr(obj, metodo)
        return f(*args)
    except Exception:
        return None


def _itens(tl, tipo, i):
    its = _chamar(tl, "GetItemListInTrack", tipo, i)
    if its is None:
        its = _chamar(tl, "GetItemsInTrack", tipo, i)
    if isinstance(its, dict):
        its = [its[k] for k in sorted(its)]
    return list(its or [])


def _prop(mpi, k):
    try:
        return mpi.GetClipProperty(k)
    except Exception:
        return None


def ler_timeline(resolve, tl=None, projeto=None):
    pm = resolve.GetProjectManager()
    projeto = projeto or pm.GetCurrentProject()
    if not projeto:
        raise Erro("nenhum projeto aberto no Resolve")
    tl = tl or projeto.GetCurrentTimeline()
    if not tl:
        raise Erro("nenhuma timeline aberta no projeto %s" % projeto.GetName())
    fps_str = _chamar(tl, "GetSetting", "timelineFrameRate") or _chamar(projeto, "GetSetting", "timelineFrameRate")
    dados = {"projeto": projeto.GetName(), "timeline": tl.GetName(), "fps_str": fps_str,
             "fps": fps_exato(fps_str), "start_frame": _chamar(tl, "GetStartFrame"),
             "start_tc": _chamar(tl, "GetStartTimecode"), "faixas": {"video": [], "audio": []}, "midias": {}}
    for tipo in ("video", "audio"):
        for i in range(1, int(tl.GetTrackCount(tipo) or 0) + 1):
            fx = {"indice": i, "nome": _chamar(tl, "GetTrackName", tipo, i),
                  "ativa": _chamar(tl, "GetIsTrackEnabled", tipo, i),
                  "subtipo": _chamar(tl, "GetTrackSubType", tipo, i) if tipo == "audio" else None, "itens": []}
            for it in _itens(tl, tipo, i):
                mpi = _chamar(it, "GetMediaPoolItem")
                arq = nfc(_prop(mpi, "File Path")) if mpi else None
                if arq and arq not in dados["midias"]:
                    dados["midias"][arq] = {"nome": _chamar(mpi, "GetName"), "fps": _prop(mpi, "FPS"),
                                            "frames": _prop(mpi, "Frames"), "start_tc": _prop(mpi, "Start TC"),
                                            "tipo": _prop(mpi, "Type"), "audio_ch": _prop(mpi, "Audio Ch"),
                                            "sample_rate": _prop(mpi, "Sample Rate"), "duracao": _prop(mpi, "Duration")}
                links = _chamar(it, "GetLinkedItems") or []
                fx["itens"].append({
                    "nome": _chamar(it, "GetName"), "inicio": _chamar(it, "GetStart"), "fim": _chamar(it, "GetEnd"),
                    "duracao": _chamar(it, "GetDuration"), "left_offset": _chamar(it, "GetLeftOffset"),
                    "right_offset": _chamar(it, "GetRightOffset"),
                    "src_ini_frame": _chamar(it, "GetSourceStartFrame"), "src_fim_frame": _chamar(it, "GetSourceEndFrame"),
                    "src_ini_tempo": _chamar(it, "GetSourceStartTime"), "src_fim_tempo": _chamar(it, "GetSourceEndTime"),
                    "habilitado": _chamar(it, "GetClipEnabled"), "id": _chamar(it, "GetUniqueId"),
                    "ligados": [_chamar(x, "GetUniqueId") for x in links], "arquivo": arq})
            dados["faixas"][tipo].append(fx)
    dados["impressao"] = impressao(dados)
    return dados, projeto, tl


def impressao(dados):
    h = hashlib.sha1()
    for tipo in ("video", "audio"):
        for fx in dados["faixas"][tipo]:
            for it in fx["itens"]:
                h.update(repr((tipo, fx["indice"], it["inicio"], it["duracao"], it["left_offset"], it["arquivo"])).encode())
    return h.hexdigest()


def imprimir_timeline(d):
    print()
    print("PASSO 3 · Timeline '%s' (projeto '%s'), %s fps, início %s" % (d["timeline"], d["projeto"], d["fps_str"], d["start_tc"]))
    fps = d["fps"] or 30.0
    nominal = int(round(fps))
    st = d["start_frame"] or 0
    for tipo in ("video", "audio"):
        for fx in d["faixas"][tipo]:
            print("  %s%d '%s'%s%s: %d itens" % (tipo[0].upper(), fx["indice"], fx["nome"] or "",
                                                 " (%s)" % fx["subtipo"] if fx["subtipo"] else "",
                                                 "" if fx["ativa"] in (None, True) else " [DESATIVADA]", len(fx["itens"])))
            if tipo != "video":
                continue
            for it in fx["itens"]:
                arq = it["arquivo"]
                cfps = fps_exato((d["midias"].get(arq) or {}).get("fps")) or fps
                lo = it["left_offset"] or 0
                print("     %s  %5d fr  %-28s origem %s–%s" % (
                    tc_de_frames(it["inicio"], nominal), it["duracao"] or 0, (os.path.basename(arq) if arq else it["nome"] or "?")[-28:],
                    hms(lo / cfps), hms((lo + (it["duracao"] or 0)) / cfps)))
    print()


# ----------------------------------------------------------------------------- passo 4: correspondência

def segmentos_da_timeline(d, flags):
    """Trechos de câmera a substituir: um por item de áudio da câmera (respeita J/L cuts);
    vídeo sem áudio ligado vira trecho alinhado ao vídeo."""
    fps = d["fps"]
    camera = set()
    for fx in d["faixas"]["video"]:
        for it in fx["itens"]:
            a = it["arquivo"]
            if a and a.lower().endswith(VIDEO_EXT):
                camera.add(a)
    segs = {}
    def chave(it):
        return (it["arquivo"], it["inicio"], it["duracao"], it["left_offset"])
    for fx in d["faixas"]["audio"]:
        for it in fx["itens"]:
            if it["arquivo"] in camera:
                k = chave(it)
                s = segs.setdefault(k, {"arquivo": it["arquivo"], "rec": it["inicio"], "L": it["duracao"],
                                        "lo": it["left_offset"], "faixas_audio": [], "origem": "áudio da câmera"})
                s["faixas_audio"].append(fx["indice"])
    for fx in d["faixas"]["video"]:
        for it in fx["itens"]:
            a = it["arquivo"]
            if a not in camera:
                continue
            mapa = it["inicio"] - (it["left_offset"] or 0)
            casados = [s for s in segs.values() if s["arquivo"] == a and s["rec"] - (s["lo"] or 0) == mapa
                       and s["rec"] < it["inicio"] + it["duracao"] and s["rec"] + s["L"] > it["inicio"]]
            if not casados:
                k = chave(it)
                segs[k] = {"arquivo": a, "rec": it["inicio"], "L": it["duracao"], "lo": it["left_offset"],
                           "faixas_audio": [], "origem": "vídeo (sem áudio da câmera na timeline)"}
                flags.append("V%d %s: vídeo de %s sem áudio da câmera na timeline; VM40 vai alinhado ao vídeo" % (
                    fx["indice"], it["inicio"], os.path.basename(a)))
            else:
                for s in casados:
                    s.setdefault("video", []).append((fx["indice"], it["inicio"], it["duracao"]))
                    if s["rec"] != it["inicio"] or s["L"] != it["duracao"]:
                        s["jl"] = True
    out = sorted(segs.values(), key=lambda s: (s["rec"], s["arquivo"]))
    for n, s in enumerate(out, 1):
        s["n"] = n
        cfps = fps_exato((d["midias"].get(s["arquivo"]) or {}).get("fps")) or fps
        s["clip_fps"] = cfps
        s["s0"] = (s["lo"] or 0) / cfps
        s["dur"] = s["L"] / fps
        if abs(cfps - fps) > 0.01:
            s["aviso_fps"] = "fps do clipe %.3f ≠ timeline %.3f" % (cfps, fps)
    return out, sorted(camera)


def _profundidade_comum(a, b):
    pa, pb = os.path.abspath(a).split(os.sep), os.path.abspath(b).split(os.sep)
    n = 0
    for x, y in zip(pa, pb):
        if x != y:
            break
        n += 1
    return n


_ENV = {}


def envelope(fonte, canais, chave):
    if chave not in _ENV:
        e, _ = fonte.energias(ENV_RATE, 0.0, None, canais)
        _ENV[chave] = (e, preparar_envelope(e))
    return _ENV[chave]


def fontes_vm40(inv, cfg):
    """Cada fonte = (wav, canal). Estéreo com canais diferentes vira duas fontes."""
    ignorar = set(cfg.get("ignorar", []))
    tx_cfg = cfg.get("tx", {})
    out = []
    for w in inv["wavs"]:
        if w.get("erro") or w.get("duplicado_de") or w["caminho"] in ignorar:
            continue
        tx = tx_cfg.get(w["caminho"]) or tx_cfg.get(os.path.basename(w["caminho"])) or w.get("tx")
        if w["canais"] > 1 and w.get("canais_iguais") is False:
            for c in range(w["canais"]):
                out.append({"wav": w["caminho"], "canal": c, "tx": (tx + " " if tx else "") + "ch%d" % (c + 1), "info": w})
        else:
            out.append({"wav": w["caminho"], "canal": None, "tx": tx, "info": w})
    return out


def analisar(saida, cfg):
    inv = ler_json(os.path.join(saida, "1_inventario.json"))
    tl = ler_json(os.path.join(saida, "2_timeline.json"))
    tmp = os.path.join(saida, "cache_audio")
    os.makedirs(tmp, exist_ok=True)
    flags = []
    segs, cameras = segmentos_da_timeline(tl, flags)
    fontes = fontes_vm40(inv, cfg)
    if not fontes:
        raise Erro("nenhum WAV do VM40 utilizável no inventário")
    log("%d trechos de câmera em %d arquivos; %d fontes VM40." % (len(segs), len(cameras), len(fontes)))
    t_ini = time.time()
    resultados = {}
    for cam_path in cameras:
        usados = [s for s in segs if s["arquivo"] == cam_path]
        if not usados:
            continue
        res = {"arquivo": cam_path, "matches": [], "candidatos": [], "erro": None}
        resultados[cam_path] = res
        try:
            cam, meta = abrir_camera(cam_path, tmp)
        except (Erro, OSError) as e:
            res["erro"] = str(e)
            log("câmera %s: %s" % (os.path.basename(cam_path), e))
            continue
        res["meta"] = {k: v for k, v in meta.items() if not k.startswith("_")}
        criacao = hora_local(sony_xml(cam_path) or meta.get("criacao_xml"))
        res["criacao"] = criacao.isoformat() if criacao else None
        res["dur"] = cam.duracao()
        res["a_off"] = cam.a_off
        e_c, env_c = envelope(cam, None, ("cam", cam_path))
        if env_c is None:
            res["erro"] = "áudio da câmera vazio ou silencioso"
            continue
        # candidatos: primeiro os da mesma gravação (pasta comum mais funda), ordenados por horário
        forcados = cfg.get("forcar", {}).get(os.path.basename(cam_path))
        cands = [f for f in fontes if not forcados or os.path.basename(f["wav"]) in forcados]
        def ordem(f):
            prof = _profundidade_comum(f["wav"], cam_path)
            ini = f["info"].get("inicio")
            dt = abs((datetime.datetime.fromisoformat(ini) - criacao).total_seconds()) if (ini and criacao) else 1e9
            return (-prof, dt)
        cands.sort(key=ordem)
        niveis = []
        for f in cands:
            p = _profundidade_comum(f["wav"], cam_path)
            if not niveis or niveis[-1][0] != p:
                niveis.append((p, []))
            niveis[-1][1].append(f)
        for prof, grupo in niveis[:3]:
            if criacao and len(grupo) > 12:
                perto = [f for f in grupo if f["info"].get("inicio") and abs(
                    (datetime.datetime.fromisoformat(f["info"]["inicio"]) - criacao).total_seconds()) < 3 * 3600]
                grupo = perto or grupo
            for f in grupo:
                wav = abrir_wav(f["wav"])
                wch = None if f["canal"] is None else [f["canal"]]
                e_w, env_w = envelope(wav, wch, ("wav", f["wav"], f["canal"]))
                if env_w is None:
                    continue
                g = grosseira(env_c, env_w)
                fi = medir(cam, e_c, wav, wch, e_w, g) if g and g["z"] >= 4 else None
                classe, motivo = classificar(g, fi)
                c = {"wav": f["wav"], "canal": f["canal"], "tx": f["tx"], "grosseira": g, "classe": classe,
                     "motivo": motivo, "fina": {k: v for k, v in (fi or {}).items() if k != "medidas"} if fi else None}
                if fi:
                    c["d"] = fi["d"] - cam.a_off
                    c["incl"] = fi["inclinacao"]
                    c["t_ref"] = fi["t_ref"]
                    wd = wav.duracao()
                    c["cobre"] = [max(0.0, -c["d"]), min(res["dur"], wd - c["d"])]
                    if criacao and f["info"].get("inicio"):
                        esperado = (criacao - datetime.datetime.fromisoformat(f["info"]["inicio"])).total_seconds()
                        c["horario_diff_s"] = round(c["d"] - esperado, 1)
                res["candidatos"].append(c)
                log("  %s × %s%s: %s (z=%s, r=%s)" % (
                    os.path.basename(cam_path), os.path.basename(f["wav"]),
                    "" if f["canal"] is None else " ch%d" % (f["canal"] + 1), classe,
                    g["z"] if g else "-", fi["r_fina"] if fi else "-"))
            if any(c["classe"] in ("ALTA", "MEDIA") for c in res["candidatos"]):
                break
        aceitar = set(cfg.get("aceitar", []))
        res["matches"] = [c for c in res["candidatos"] if c["classe"] in ("ALTA", "MEDIA")
                          or (c["classe"] == "BAIXA" and os.path.basename(c["wav"]) in aceitar)]
    log("Correlação: %.0f s." % (time.time() - t_ini))
    plano = montar_plano(tl, segs, resultados, flags, cfg)
    salvar_json(os.path.join(saida, "3_plano.json"), plano)
    md = tabela_md(plano)
    with open(os.path.join(saida, "3_tabela.md"), "w", encoding="utf-8") as f:
        f.write(md)
    print()
    print(md)
    log("Tabela salva em", os.path.join(saida, "3_tabela.md"))
    return plano


def _faixas(matches, memoria):
    """Agrupa as fontes em faixas (uma por transmissor). Sem nome de TX, um WAV fica sempre
    na mesma faixa (memoria) e dois WAVs que tocam juntos vão para faixas diferentes."""
    for m in matches:
        if m.get("tx"):
            m["faixa"] = "VM40 " + m["tx"]
    sem = sorted([m for m in matches if not m.get("tx")], key=lambda m: (m["cobre"][0], os.path.basename(m["wav"])))
    ocupadas = {}

    def livre(nome, m):
        return all(x["cobre"][1] <= m["cobre"][0] + 0.5 or x["cobre"][0] >= m["cobre"][1] - 0.5
                   for x in ocupadas.get(nome, []))
    for m in sem:
        chave = (m["wav"], m["canal"])
        nome = memoria.get(chave)
        if nome is None or not livre(nome, m):
            n = 1
            while not livre("VM40 %d" % n, m):
                n += 1
            nome = "VM40 %d" % n
        memoria[chave] = nome
        ocupadas.setdefault(nome, []).append(m)
        m["faixa"] = nome


def montar_plano(tl, segs, resultados, flags, cfg):
    fps = tl["fps"]
    deriva_por_trecho = cfg.get("deriva") == "por-trecho"
    pend = list(flags)
    todas_faixas = set()
    memoria = {}
    for cam_path, res in sorted(resultados.items()):
        _faixas(res["matches"], memoria)
        por_faixa = {}
        for m in res["matches"]:
            por_faixa.setdefault(m["faixa"], []).append(m)
        for nome, ms in por_faixa.items():
            ms.sort(key=lambda m: m["cobre"][0])
            for a, b in zip(ms, ms[1:]):
                if a["cobre"][1] > b["cobre"][0] + 0.5:
                    pend.append("%s: %s e %s cobrem o mesmo tempo na faixa %s (ambíguo)" % (
                        os.path.basename(cam_path), os.path.basename(a["wav"]), os.path.basename(b["wav"]), nome))
        res["faixas"] = sorted(por_faixa)
        todas_faixas.update(por_faixa)
        if res.get("erro"):
            pend.append("%s: %s" % (os.path.basename(cam_path), res["erro"]))
        elif not res["matches"]:
            baixa = [c for c in res["candidatos"] if c["classe"] == "BAIXA"]
            pend.append("%s: sem correspondência%s" % (os.path.basename(cam_path),
                        " (baixa confiança com %s)" % ", ".join(os.path.basename(c["wav"]) for c in baixa) if baixa else ""))
        for m in res["matches"]:
            if m.get("horario_diff_s") is not None and abs(m["horario_diff_s"]) > 120:
                m["obs_horario"] = "horário do arquivo difere %.0f s do medido (relógio?)" % m["horario_diff_s"]
    pecas = []
    for s in segs:
        res = resultados.get(s["arquivo"])
        s["pecas"] = []
        if not res or not res["matches"]:
            s["status"] = "sem VM40"
            continue
        if s.get("aviso_fps"):
            pend.append("trecho %d (%s): %s; confira" % (s["n"], os.path.basename(s["arquivo"]), s["aviso_fps"]))
        coberto_por_todas = True
        for nome in res["faixas"]:
            ms = sorted([m for m in res["matches"] if m["faixa"] == nome], key=lambda m: m["cobre"][0])
            t_ini, t_fim = s["s0"], s["s0"] + s["dur"]
            fr_ini = 0
            for m in ms:
                a = max(t_ini, m["cobre"][0])
                b = min(t_fim, m["cobre"][1])
                if b - a < 1.0 / fps:
                    continue
                f0 = int(math.ceil((a - t_ini) * fps - 1e-6))
                f1 = int(math.floor((b - t_ini) * fps + 1e-6))
                f0 = max(f0, fr_ini)
                if f1 <= f0:
                    continue
                d = m["d"]
                if deriva_por_trecho:
                    tm = (t_ini + (f0 + f1) / 2.0 / fps)
                    d = m["d"] + m["incl"] * (tm - m["t_ref"])
                p = {"trecho": s["n"], "faixa": nome, "wav": m["wav"], "canal": m["canal"],
                     "rec": s["rec"] + f0, "L": f1 - f0, "w0": t_ini + f0 / fps + d, "d": d,
                     "incl": 0.0 if deriva_por_trecho else m["incl"], "t_ref": m["t_ref"],
                     "camera": s["arquivo"], "classe": m["classe"]}
                s["pecas"].append(p)
                pecas.append(p)
                fr_ini = f1
            if fr_ini < s["L"]:
                coberto_por_todas = False
                falta = (s["L"] - fr_ini) / fps
                pend.append("trecho %d (%s), faixa %s: %.2f s sem áudio do VM40 (gravação não cobre)" % (
                    s["n"], os.path.basename(s["arquivo"]), nome, falta))
        s["status"] = "ok" if coberto_por_todas else "parcial"
    # deriva no trecho usado
    for cam_path, res in resultados.items():
        usados = [s for s in segs if s["arquivo"] == cam_path]
        if not usados:
            continue
        span = max(s["s0"] + s["dur"] for s in usados) - min(s["s0"] for s in usados)
        for m in res["matches"]:
            m["deriva_ms_no_uso"] = round(1000 * abs(m["incl"]) * span, 1)
            if abs(m["incl"]) * span > LIMIAR_DERIVA and not deriva_por_trecho:
                pend.append("%s × %s: deriva de relógio de %.1f ms ao longo do trecho usado (%.0f ppm). "
                            "Opções: aceitar offset único ou usar \"deriva\": \"por-trecho\" na config." % (
                                os.path.basename(cam_path), os.path.basename(m["wav"]), m["deriva_ms_no_uso"],
                                1e6 * m["incl"]))
    # cópias recortadas: uma por (wav, canal, câmera) — ou por peça, com deriva por trecho
    grupos = {}
    for p in pecas:
        chave = (p["wav"], p["canal"], p["camera"]) if not deriva_por_trecho else (p["wav"], p["canal"], p["camera"], p["trecho"])
        grupos.setdefault(chave, []).append(p)
    copias = []
    for n, (chave, ps) in enumerate(sorted(grupos.items(), key=lambda kv: (kv[0][0], kv[0][2])), 1):
        d = ps[0]["d"]
        resto = (d * fps - round(d * fps)) / fps
        precisa = abs(resto) > LIMIAR_SUBFRAME or ps[0]["canal"] is not None
        g = {"id": n, "wav": chave[0], "canal": chave[1], "camera": chave[2], "d": d,
             "resto_subframe_ms": round(1000 * resto, 2), "copia": precisa,
             "motivo": ("resto sub-frame %.1f ms" % (1000 * resto)) if abs(resto) > LIMIAR_SUBFRAME else
                       ("canal %d de WAV estéreo" % (chave[1] + 1) if chave[1] is not None else "")}
        for p in ps:
            p["grupo"] = n
        copias.append(g)
    # faixas de áudio da câmera: desativar a faixa inteira ou só os clipes
    desativar = {"faixas": [], "clipes": []}
    status_seg = {}
    for s in segs:
        for fa in s["faixas_audio"]:
            status_seg[(fa, s["rec"], s["arquivo"])] = s["status"]
    for fx in tl["faixas"]["audio"]:
        itens = fx["itens"]
        if not itens:
            continue
        cam_ok = [it for it in itens if status_seg.get((fx["indice"], it["inicio"], it["arquivo"])) == "ok"]
        cam_todos = [it for it in itens if (fx["indice"], it["inicio"], it["arquivo"]) in status_seg]
        if not cam_ok:
            continue
        if len(cam_ok) == len(itens):
            desativar["faixas"].append(fx["indice"])
        else:
            desativar["clipes"] += [{"faixa": fx["indice"], "inicio": it["inicio"], "arquivo": it["arquivo"]} for it in cam_ok]
            outros = len(itens) - len(cam_todos)
            pend.append("A%d: %d clipes da câmera com VM40 serão desativados um a um; ficam ativos %d sem VM40 completo%s" % (
                fx["indice"], len(cam_ok), len(cam_todos) - len(cam_ok),
                " e %d de outra origem (música/efeitos)" % outros if outros else ""))
    n_max = max([len(r.get("faixas", [])) for r in resultados.values()] or [0])
    for cam_path, r in resultados.items():
        if r["matches"] and len(r["faixas"]) < n_max:
            pend.append("%s: só %d de %d transmissores encontrados (falta um falante?)" % (
                os.path.basename(cam_path), len(r["faixas"]), n_max))
    for s in segs:
        if s.get("jl"):
            pend.append("trecho %d: áudio da câmera não coincide com o vídeo (J/L cut); VM40 segue o áudio" % s["n"])
    return {"versao": VERSAO, "gerado": datetime.datetime.now().isoformat(), "projeto": tl["projeto"],
            "timeline": tl["timeline"], "impressao": tl["impressao"], "fps": fps, "fps_str": tl["fps_str"],
            "start_frame": tl["start_frame"], "faixas_vm40": sorted(todas_faixas), "segmentos": segs,
            "cameras": {k: {kk: vv for kk, vv in v.items()} for k, v in resultados.items()},
            "copias": copias, "desativar": desativar, "pendencias": pend,
            "deriva_por_trecho": deriva_por_trecho}


def tabela_md(plano):
    fps = plano["fps"]
    nominal = int(round(fps))
    L = ["# VM40 · correspondência para a timeline '%s'" % plano["timeline"], "",
         "Projeto '%s', %s fps. Gerado em %s." % (plano["projeto"], plano["fps_str"], plano["gerado"][:19]), "",
         "## Por arquivo de câmera", "",
         "| Câmera | VM40 (faixa) | Offset | Confiança | Pico (z / r env / r fino) | Deriva no uso | Horário | Obs |",
         "|---|---|---|---|---|---|---|---|"]
    for cam, r in sorted(plano["cameras"].items()):
        nome = os.path.basename(cam)
        if r.get("erro") or not r["candidatos"]:
            L.append("| %s | — | — | **SEM** | — | — | — | %s |" % (nome, r.get("erro") or "nenhum candidato"))
            continue
        mostrados = r["matches"] or sorted(r["candidatos"], key=lambda c: -(c["grosseira"] or {}).get("z", 0))[:1]
        for c in mostrados:
            g, fi = c["grosseira"] or {}, c["fina"] or {}
            off = ("%+.6f s (%+d amostras)" % (c["d"], round(c["d"] * (abrir_wav(c["wav"]).sr))) if "d" in c else "—")
            classe = c["classe"] if c in r["matches"] else c["classe"] + " (não usado)"
            L.append("| %s | %s%s (%s) | %s | **%s** | %s / %s / %s | %s | %s | %s |" % (
                nome, os.path.basename(c["wav"]), "" if c["canal"] is None else " ch%d" % (c["canal"] + 1),
                c.get("faixa", "—"), off, classe, g.get("z", "—"), g.get("r_env", "—"), fi.get("r_fina", "—"),
                ("%s ms" % c["deriva_ms_no_uso"]) if "deriva_ms_no_uso" in c else "—",
                ("%+.0f s" % c["horario_diff_s"]) if c.get("horario_diff_s") is not None else "—",
                "; ".join(x for x in (c.get("motivo"), c.get("obs_horario"),
                                      "polaridade invertida" if fi.get("polaridade") == "invertida" else "") if x)))
    L += ["", "## Por clipe da timeline", "",
          "| # | Timeline | Duração | Câmera | Origem (in–out) | VM40 | Início no WAV | Situação |", "|---|---|---|---|---|---|---|---|"]
    for s in plano["segmentos"]:
        vm = "<br>".join("%s: %s%s" % (p["faixa"], os.path.basename(p["wav"]),
                                        "" if p["L"] == s["L"] else " (%d fr)" % p["L"]) for p in s["pecas"]) or "—"
        w0 = "<br>".join(hms(p["w0"]) for p in s["pecas"]) or "—"
        L.append("| %d | %s | %d fr | %s | %s–%s | %s | %s | %s |" % (
            s["n"], tc_de_frames(s["rec"], nominal), s["L"], os.path.basename(s["arquivo"]), hms(s["s0"]),
            hms(s["s0"] + s["dur"]), vm, w0, s["status"]))
    L += ["", "## Cópias recortadas previstas", ""]
    cps = [g for g in plano["copias"] if g["copia"]]
    if cps:
        for g in cps:
            L.append("- %s%s para %s: %s" % (os.path.basename(g["wav"]), "" if g["canal"] is None else " ch%d" % (g["canal"] + 1),
                                             os.path.basename(g["camera"]), g["motivo"]))
    else:
        L.append("- nenhuma: todos os restos sub-frame ficaram abaixo de %.0f ms" % (1000 * LIMIAR_SUBFRAME))
    dz = plano["desativar"]
    L += ["", "## Áudio da câmera na cópia da timeline", "",
          "- faixas desativadas inteiras: %s" % (", ".join("A%d" % i for i in dz["faixas"]) or "nenhuma"),
          "- clipes desativados um a um: %d" % len(dz["clipes"]), "", "## Pendências e dúvidas", ""]
    L += ["- " + p for p in plano["pendencias"]] or ["- nenhuma"]
    L.append("")
    return "\n".join(L)


# ----------------------------------------------------------------------------- passo 5 e 6: aplicar

def escrever_copia(wav_path, ini, fim, canal, destino):
    """Copia as amostras [ini, fim) do WAV (e só um canal, se pedido) sem converter nada."""
    i = ler_wav(wav_path)
    ba, bps = i["block_align"], i["bits"] // 8
    ch = 1 if canal is not None else i["canais"]
    ba_out = bps * ch
    n = fim - ini
    tam_data = n * ba_out
    if tam_data > 0xFFFFFFFF - 100:
        raise Erro("cópia passaria de 4 GB")
    tag = 3 if i["tipo"] == "float" else 1
    fmt = struct.pack("<HHIIHH", tag, ch, i["sr"], i["sr"] * ba_out, ba_out, i["bits"])
    extra = b"fact" + struct.pack("<II", 4, n) if tag == 3 else b""
    with open(wav_path, "rb") as src, open(destino, "xb") as out:
        out.write(b"RIFF" + struct.pack("<I", 4 + 8 + len(fmt) + len(extra) + 8 + tam_data + (tam_data & 1)) + b"WAVE")
        out.write(b"fmt " + struct.pack("<I", len(fmt)) + fmt + extra)
        out.write(b"data" + struct.pack("<I", tam_data))
        src.seek(i["data_off"] + ini * ba)
        falta = n
        lote = max(1, (8 << 20) // ba)
        while falta > 0:
            k = min(lote, falta)
            buf = src.read(k * ba)
            if canal is None:
                out.write(buf)
            else:
                m = len(buf) // ba
                o = bytearray(m * bps)
                for j in range(bps):
                    o[j::bps] = buf[canal * bps + j::ba][:m]
                out.write(bytes(o))
            falta -= k
        if tam_data & 1:
            out.write(b"\x00")


def pasta_copias(plano, cfg, inv):
    if cfg.get("saida_wav"):
        base = cfg["saida_wav"]
    else:
        wav = next(g["wav"] for g in plano["copias"] if g["copia"])
        pasta = next((p for p in inv["pastas_vm40"] if dentro(wav, p)), os.path.dirname(wav))
        base = os.path.dirname(pasta)
    nome = "VM40 SINCRONIZADO - %s - %s" % (nome_seguro(plano["timeline"]), time.strftime("%Y%m%d-%H%M"))
    destino = os.path.join(base, nome)
    for p in inv["pastas_vm40"]:
        if dentro(destino, p):
            raise Erro("a pasta das cópias não pode ficar dentro da pasta original do VM40: %s" % destino)
    if os.path.exists(destino):
        raise Erro("pasta já existe, não sobrescrevo: %s" % destino)
    return destino


def gerar_copias(plano, cfg, inv, fps):
    """Corta cada cópia num início exato de amostra que deixa o trecho no grid de frames."""
    precisa = [g for g in plano["copias"] if g["copia"]]
    destino = pasta_copias(plano, cfg, inv) if precisa else None
    if destino:
        os.makedirs(destino)
        log("Cópias recortadas em:", destino)
    manifesto = []
    for g in plano["copias"]:
        ps = [p for s in plano["segmentos"] for p in s["pecas"] if p["grupo"] == g["id"]]
        info = ler_wav(g["wav"])
        sr = info["sr"]
        if not g["copia"]:
            g["arquivo"], g["c0"] = g["wav"], 0
            continue
        d = g["d"]
        w_min = min(p["w0"] for p in ps)
        w_max = max(p["w0"] + p["L"] / fps for p in ps)
        alvo = max(0.0, w_min - FOLGA_COPIA)
        j = min(int(math.ceil((d - alvo) * fps - 1e-9)), int(math.floor(d * fps + 1e-9)))
        c = d - j / fps
        c0 = int(round(c * sr))
        c_fim = min(info["frames"], int(math.ceil((w_max + FOLGA_COPIA) * sr)))
        nome = "%s__para_%s%s__a%d.wav" % (os.path.splitext(os.path.basename(g["wav"]))[0],
                                         os.path.splitext(os.path.basename(g["camera"]))[0],
                                         "" if g["canal"] is None else "_ch%d" % (g["canal"] + 1), c0)
        if len(set(p["trecho"] for p in ps)) == 1 and plano.get("deriva_por_trecho"):
            nome = nome[:-4] + "_t%03d.wav" % ps[0]["trecho"]
        arq = os.path.join(destino, nome_seguro(nome))
        escrever_copia(g["wav"], c0, c_fim, g["canal"], arq)
        g["arquivo"], g["c0"] = arq, c0
        manifesto.append({"copia": arq, "original": g["wav"], "canal": g["canal"], "amostra_inicial": c0,
                          "amostra_final": c_fim, "sr": sr, "camera": g["camera"], "offset_s": d})
    if destino:
        salvar_json(os.path.join(destino, "_origem_das_copias.json"), manifesto)
    return destino


def _achar_timeline(projeto, nome):
    for i in range(1, int(projeto.GetTimelineCount() or 0) + 1):
        t = projeto.GetTimelineByIndex(i)
        if t and t.GetName() == nome:
            return t
    return None


def _bin(mp, nome):
    raiz = mp.GetRootFolder()
    for f in raiz.GetSubFolderList() or []:
        if f.GetName() == nome:
            return f
    return mp.AddSubFolder(raiz, nome)


def aplicar(saida, cfg, confirmo):
    plano = ler_json(os.path.join(saida, "3_plano.json"))
    inv = ler_json(os.path.join(saida, "1_inventario.json"))
    if not confirmo:
        raise Erro("aplicar só roda com --confirmo (ou VM40_ARGS = \"aplicar --confirmo\"), depois de você ver a tabela.")
    pecas = [p for s in plano["segmentos"] for p in s["pecas"]]
    if not pecas:
        raise Erro("o plano não tem nenhum trecho com VM40")
    resolve = conectar_resolve()
    api = checar_api(resolve)
    pm = resolve.GetProjectManager()
    projeto = pm.GetCurrentProject()
    if not projeto or projeto.GetName() != plano["projeto"]:
        raise Erro("o projeto aberto não é '%s'" % plano["projeto"])
    orig = _achar_timeline(projeto, plano["timeline"])
    if not orig:
        raise Erro("timeline '%s' não encontrada" % plano["timeline"])
    agora, _, _ = ler_timeline(resolve, orig, projeto)
    if agora["impressao"] != plano["impressao"]:
        raise Erro("a timeline mudou desde a análise. Rode 'preparar' de novo.")
    fps = plano["fps"]
    # 1) cópias recortadas (antes de mexer no Resolve)
    pasta = gerar_copias(plano, cfg, inv, fps)
    # 2) timeline duplicada
    nome_novo = cfg.get("nome_timeline") or plano["timeline"] + " - VM40"
    base, k = nome_novo, 2
    while _achar_timeline(projeto, nome_novo):
        nome_novo = "%s (%d)" % (base, k)
        k += 1
    projeto.SetCurrentTimeline(orig)
    nova = _chamar(orig, "DuplicateTimeline", nome_novo)
    if not nova:
        raise Erro("DuplicateTimeline falhou ou não existe nesta versão. Duplique a timeline à mão "
                   "(botão direito > Duplicate Timeline) e me avise o nome.")
    projeto.SetCurrentTimeline(nova)
    log("Timeline nova:", nova.GetName())
    copia, _, _ = ler_timeline(resolve, nova, projeto)
    if impressao(copia) != plano["impressao"]:
        raise Erro("a cópia da timeline não ficou idêntica à original; parei sem alterar nada nela.")
    # 3) bin VM40
    mp = projeto.GetMediaPool()
    pasta_bin = _bin(mp, cfg.get("bin", "VM40"))
    mp.SetCurrentFolder(pasta_bin)
    existentes = {}
    for it in pasta_bin.GetClipList() or []:
        existentes[nfc(_prop(it, "File Path"))] = it
    arquivos = sorted(set(nfc(g["arquivo"]) for g in plano["copias"] if any(p["grupo"] == g["id"] for p in pecas)))
    novos = [a for a in arquivos if a not in existentes]
    if novos:
        for it in mp.ImportMedia(novos) or []:
            existentes[nfc(_prop(it, "File Path"))] = it
    faltou = [a for a in arquivos if a not in existentes]
    if faltou:
        raise Erro("o Resolve não importou: %s" % ", ".join(faltou))
    # 4) faixas novas, uma por transmissor
    trilhas = {}
    for nome in plano["faixas_vm40"]:
        mono = all(abrir_wav(g["arquivo"]).canais == 1 for g in plano["copias"]
                   if any(p["grupo"] == g["id"] and p["faixa"] == nome for p in pecas))
        sub_tipo = "mono" if mono else "stereo"
        ok = _chamar(nova, "AddTrack", "audio", sub_tipo)
        if not ok:
            ok = _chamar(nova, "AddTrack", "audio", {"audioType": sub_tipo})
        if not ok:
            raise Erro("AddTrack falhou")
        idx = int(nova.GetTrackCount("audio"))
        _chamar(nova, "SetTrackName", "audio", idx, nome)
        trilhas[nome] = idx
        log("Faixa A%d '%s' (%s)" % (idx, nome, sub_tipo))
    # 5) posicionar. A 1ª peça calibra a convenção da API (endFrame inclusivo ou não,
    #    recordFrame absoluto ou não); a 1ª peça de cada arquivo calibra a origem
    #    (startFrame contado do início do arquivo ou do timecode BWF).
    grupos = {g["id"]: g for g in plano["copias"]}
    conv = {"fim_inclusivo": False, "desloc_rec": 0, "desloc_src": {}, "origem": None}
    sr_de = {}

    def tc_do(arq):
        return frames_de_tc(_prop(existentes[arq], "Start TC"), fps)

    def info_clip(p):
        g = grupos[p["grupo"]]
        arq = nfc(g["arquivo"])
        if arq not in conv["desloc_src"] and conv["origem"] == "timecode":
            conv["desloc_src"][arq] = tc_do(arq)
        if g["wav"] not in sr_de:
            sr_de[g["wav"]] = ler_wav(g["wav"])["sr"]
        u0 = p["w0"] - g["c0"] / float(sr_de[g["wav"]])
        S = int(round(u0 * fps))
        p["S"], p["resto_ms"] = S, round(1000 * (u0 - S / fps), 3)
        S_api = S + conv["desloc_src"].get(arq, 0)
        return {"mediaPoolItem": existentes[arq], "startFrame": S_api,
                "endFrame": S_api + p["L"] - (1 if conv["fim_inclusivo"] else 0),
                "recordFrame": p["rec"] + conv["desloc_rec"], "trackIndex": trilhas[p["faixa"]], "mediaType": 2}

    def estado(item):
        return (_chamar(item, "GetStart"), _chamar(item, "GetDuration"), _chamar(item, "GetLeftOffset"))

    global_ok = False
    calibrados = set()
    colocados, erros = [], []
    for p in pecas:
        arq = nfc(grupos[p["grupo"]]["arquivo"])
        item = None
        tentou_tc = False
        for tentativa in range(4):
            res = mp.AppendToTimeline([info_clip(p)])
            if not res:
                tc = tc_do(arq)
                if arq not in calibrados and not tentou_tc and tc and conv["desloc_src"].get(arq, 0) != tc:
                    tentou_tc = True       # recusou: talvez startFrame conte a partir do timecode do clipe
                    conv["desloc_src"][arq] = tc
                    log("Calibração (%s): recusado; tento a origem contada do timecode %s" % (
                        os.path.basename(arq), _prop(existentes[arq], "Start TC")))
                    continue
                if not global_ok:
                    raise Erro("AppendToTimeline recusou a 1ª peça (recordFrame/trackIndex existem nesta versão?). "
                               "A timeline '%s' ficou só com a cópia; pode apagá-la." % nome_novo)
                break
            item = res[0]
            st, du, lo = estado(item)
            if (st, du, lo) == (p["rec"], p["L"], p["S"]):
                global_ok = True
                calibrados.add(arq)
                tc = tc_do(arq)
                if tc and conv["origem"] is None:
                    conv["origem"] = "timecode" if conv["desloc_src"].get(arq, 0) == tc else "inicio_do_arquivo"
                break
            if global_ok and arq in calibrados:
                break          # diferença real: fica registrada abaixo
            log("Calibração (%s, tentativa %d): início %s/%s, duração %s/%s, origem %s/%s" % (
                os.path.basename(arq), tentativa + 1, st, p["rec"], du, p["L"], lo, p["S"]))
            _chamar(nova, "DeleteClips", [item], False)
            item = None
            if not global_ok:
                if du == p["L"] + 1 and not conv["fim_inclusivo"]:
                    conv["fim_inclusivo"] = True
                if st is not None and st != p["rec"]:
                    conv["desloc_rec"] += p["rec"] - st
            if lo is not None and lo != p["S"]:
                conv["desloc_src"][arq] = conv["desloc_src"].get(arq, 0) + p["S"] - lo
        else:
            raise Erro("não consegui calibrar o AppendToTimeline com %s. A timeline '%s' ficou incompleta; "
                       "pode apagá-la." % (os.path.basename(arq), nome_novo))
        colocados.append({"peca": p, "item": item})
        if item is None:
            erros.append("trecho %d (%s): AppendToTimeline falhou" % (p["trecho"], p["faixa"]))
            continue
        st, du, lo = estado(item)
        if (st, du, lo) != (p["rec"], p["L"], p["S"]):
            erros.append("trecho %d (%s): pedido início %s dur %s origem %s, ficou %s/%s/%s" % (
                p["trecho"], p["faixa"], p["rec"], p["L"], p["S"], st, du, lo))
    log("%d peças colocadas, %d com problema." % (len(colocados), len(erros)))
    # 6) áudio da câmera: desativa (não apaga)
    dz = plano["desativar"]
    feitos = []
    for i in dz["faixas"]:
        if _chamar(nova, "SetTrackEnable", "audio", i, False):
            feitos.append("faixa A%d desativada" % i)
        else:
            n = 0
            for it in _itens(nova, "audio", i):
                if _chamar(it, "SetClipEnabled", False):
                    n += 1
            feitos.append("faixa A%d: SetTrackEnable indisponível; %d clipes desativados" % (i, n))
    alvo = {(c["faixa"], c["inicio"], c["arquivo"]) for c in dz["clipes"]}
    n = 0
    for fx in set(c["faixa"] for c in dz["clipes"]):
        for it in _itens(nova, "audio", fx):
            mpi = _chamar(it, "GetMediaPoolItem")
            if (fx, _chamar(it, "GetStart"), nfc(_prop(mpi, "File Path")) if mpi else None) in alvo:
                if _chamar(it, "SetClipEnabled", False):
                    n += 1
    if dz["clipes"]:
        feitos.append("%d de %d clipes da câmera desativados" % (n, len(dz["clipes"])))
        if n < len(dz["clipes"]):
            erros.append("não consegui desativar %d clipes da câmera (SetClipEnabled)" % (len(dz["clipes"]) - n))
    for f in feitos:
        log(f)
    _chamar(pm, "SaveProject")
    aplicado = {"gerado": datetime.datetime.now().isoformat(), "timeline_nova": nome_novo, "faixas": trilhas,
                "pasta_copias": pasta, "convencao": conv, "erros": erros, "desativado": feitos, "api": api,
                "pecas": [{k: v for k, v in c["peca"].items()} for c in colocados],
                "arquivos": {g["id"]: g.get("arquivo") for g in plano["copias"]},
                "c0": {g["id"]: g.get("c0") for g in plano["copias"]}}
    salvar_json(os.path.join(saida, "4_aplicado.json"), aplicado)
    for e in erros:
        log("PROBLEMA:", e)
    return aplicado


# ----------------------------------------------------------------------------- passo 7 e 8

def verificar(saida, cfg, n_amostra=8):
    plano = ler_json(os.path.join(saida, "3_plano.json"))
    ap = ler_json(os.path.join(saida, "4_aplicado.json"))
    resolve = conectar_resolve()
    projeto = resolve.GetProjectManager().GetCurrentProject()
    nova = _achar_timeline(projeto, ap["timeline_nova"])
    if not nova:
        raise Erro("timeline '%s' não encontrada" % ap["timeline_nova"])
    fps = plano["fps"]
    tmp = os.path.join(saida, "cache_audio")
    linhas, problemas = [], []
    itens_por_faixa = {}
    for nome, idx in ap["faixas"].items():
        itens_por_faixa[nome] = {_chamar(it, "GetStart"): it for it in _itens(nova, "audio", idx)}
    pecas = ap["pecas"]
    for p in pecas:
        it = itens_por_faixa.get(p["faixa"], {}).get(p["rec"])
        if not it:
            problemas.append("trecho %d (%s): item não encontrado na faixa" % (p["trecho"], p["faixa"]))
            p["ok_comprimento"] = False
            continue
        du = _chamar(it, "GetDuration")
        p["ok_comprimento"] = (du == p["L"])
        if not p["ok_comprimento"]:
            problemas.append("trecho %d (%s): %s frames no lugar de %s" % (p["trecho"], p["faixa"], du, p["L"]))
        p["lo_real"] = _chamar(it, "GetLeftOffset")
    # medida de áudio numa amostra das peças: as mais longas e espalhadas
    ordem = sorted(pecas, key=lambda p: -p["L"])
    escolhidas = ordem[:max(1, n_amostra // 2)]
    resto = [p for p in pecas if p not in escolhidas]
    if resto:
        passo = max(1, len(resto) // max(1, n_amostra - len(escolhidas)))
        escolhidas += resto[::passo][:n_amostra - len(escolhidas)]
    for p in escolhidas:
        if p.get("lo_real") is None:
            continue
        try:
            cam, _ = abrir_camera(p["camera"], tmp)
            arq = ap["arquivos"][str(p["grupo"])]
            wav = abrir_wav(arq)
            seg = next(s for s in plano["segmentos"] if s["n"] == p["trecho"])
            u0 = p["lo_real"] / fps                          # início da peça no arquivo colocado (s)
            t0 = seg["s0"] + (p["rec"] - seg["rec"]) / fps   # o mesmo instante no arquivo da câmera (s)
            dur = p["L"] / fps
            ta = t0 - cam.a_off                              # em tempo do áudio da câmera
            env, _ = cam.energias(ENV_RATE, ta, dur)
            if len(env) < 4:
                continue
            q = max(range(len(env) - 10 if len(env) > 12 else len(env)), key=lambda i: env[i] or 0)
            t = ta + q / ENV_RATE
            d_colocado = u0 - t0 + cam.a_off                 # wav = áudio da câmera + d
            f = fina(cam, wav, None, d_colocado, t, dur=0.5, busca=0.02)
            if not f:
                continue
            erro_ms = 1000 * (f["d"] - d_colocado)
            # esperado: o resto sub-frame que sobrou (original sem recorte) + a deriva até este ponto
            esperado = p.get("resto_ms", 0.0) + 1000 * p.get("incl", 0.0) * (t - p.get("t_ref", t))
            linhas.append((p, erro_ms, esperado, f["r"]))
            if abs(erro_ms - esperado) > 1.5:
                problemas.append("trecho %d (%s): áudio colocado está %.1f ms fora (esperado %.1f)" % (
                    p["trecho"], p["faixa"], erro_ms, esperado))
        except (Erro, OSError, StopIteration) as e:
            problemas.append("trecho %d: não consegui medir (%s)" % (p["trecho"], e))
    # relatório final
    md = [tabela_md(plano), "## Timeline nova", "",
          "- **%s** (a original '%s' não foi alterada)" % (ap["timeline_nova"], plano["timeline"]),
          "- faixas VM40: %s" % ", ".join("A%d %s" % (i, n) for n, i in sorted(ap["faixas"].items(), key=lambda x: x[1])),
          "- áudio da câmera: %s" % ("; ".join(ap["desativado"]) or "nada desativado"),
          "- arquivos gerados: %s" % (ap["pasta_copias"] or "nenhum (os WAVs originais foram usados direto)"), "",
          "## Verificação (passo 7)", "",
          "- comprimento: %d de %d trechos batem com o clipe" % (sum(1 for p in pecas if p.get("ok_comprimento")), len(pecas)), "",
          "Erro medido = quanto o VM40 colocado está deslocado da câmera, por correlação na posição final. "
          "Esperado = resto sub-frame (WAV original usado sem recorte) mais a deriva de relógio até o ponto medido.", "",
          "| # | Faixa | Câmera | Erro medido | Esperado | r |", "|---|---|---|---|---|---|"]
    for p, e, esp, r in linhas:
        md.append("| %d | %s | %s | %+.2f ms | %+.2f ms | %.2f |" % (
            p["trecho"], p["faixa"], os.path.basename(p["camera"]), e, esp, r))
    md += ["", "### Problemas na verificação", ""] + (["- " + x for x in problemas + ap.get("erros", [])] or ["- nenhum"])
    texto = "\n".join(md) + "\n"
    with open(os.path.join(saida, "5_relatorio.md"), "w", encoding="utf-8") as f:
        f.write(texto)
    print(texto)
    log("Relatório final:", os.path.join(saida, "5_relatorio.md"))
    return linhas, problemas


# ----------------------------------------------------------------------------- linha de comando

AJUDA = """uso: python3 vm40_sync.py <etapa> [opções]

etapas:
  inventario [CAMINHO ...]   passo 1: acha o SSD e lista os WAVs do VM40 (só lê)
  timeline                   passos 2 e 3: conecta ao Resolve e lê a timeline atual (só lê)
  analisar                   passo 4: correspondência e offsets; mostra a tabela (só lê)
  preparar [CAMINHO ...]     inventario + timeline + analisar
  aplicar --confirmo         passos 5 e 6, numa cópia "<timeline> - VM40"
  verificar                  passos 7 e 8: confere e escreve 5_relatorio.md

opções:
  --trabalho PASTA   onde ficam os JSON e relatórios (padrão: ~/Movies/VM40_SINCRONIA)
  --config ARQ       JSON com ajustes (padrão: <trabalho>/config_vm40.json, se existir):
                     {"tx": {"arquivo.wav": "TX1"}, "ignorar": [...], "aceitar": ["x.wav"],
                      "forcar": {"C0001.MP4": ["a.wav"]}, "deriva": "por-trecho",
                      "saida_wav": "/Volumes/SSD/pasta nova", "nome_timeline": "...", "bin": "VM40"}
"""


def main(argv):
    args = list(argv)
    if not args or args[0] in ("-h", "--help", "ajuda"):
        print(AJUDA)
        return 0
    etapa = args.pop(0)
    trabalho, config, confirmo, caminhos = PASTA_TRABALHO, None, False, []
    while args:
        a = args.pop(0)
        if a == "--trabalho":
            trabalho = os.path.expanduser(args.pop(0))
        elif a == "--config":
            config = os.path.expanduser(args.pop(0))
        elif a == "--confirmo":
            confirmo = True
        else:
            caminhos.append(a)
    os.makedirs(trabalho, exist_ok=True)
    config = config or os.path.join(trabalho, "config_vm40.json")
    cfg = ler_json(config) if os.path.exists(config) else {}
    if cfg:
        log("Config:", config)
    try:
        if etapa in ("inventario", "preparar"):
            inventario(caminhos, trabalho)
        if etapa in ("timeline", "preparar"):
            r = conectar_resolve()
            api = checar_api(r)
            dados, _, _ = ler_timeline(r)
            dados["api"] = api
            salvar_json(os.path.join(trabalho, "2_timeline.json"), dados)
            imprimir_timeline(dados)
        if etapa in ("analisar", "preparar"):
            analisar(trabalho, cfg)
            print("Nada foi alterado. Confira a tabela; para aplicar: python3 vm40_sync.py aplicar --confirmo")
        if etapa == "aplicar":
            aplicar(trabalho, cfg, confirmo)
            verificar(trabalho, cfg)
        if etapa == "verificar":
            verificar(trabalho, cfg)
        if etapa not in ("inventario", "timeline", "analisar", "preparar", "aplicar", "verificar"):
            print(AJUDA)
            return 2
    except Erro as e:
        print()
        print("[VM40] PAROU:", e)
        return 1
    finally:
        try:
            with open(os.path.join(trabalho, "log.txt"), "a", encoding="utf-8") as f:
                f.write("\n".join(["--- %s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), etapa)] + _LOG) + "\n")
            del _LOG[:]
        except OSError:
            pass
    return 0


if "VM40_ARGS" in globals():
    main(shlex.split(globals()["VM40_ARGS"]))
elif __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

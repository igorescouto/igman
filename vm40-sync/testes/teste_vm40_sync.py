#!/usr/bin/env python3
"""Teste de ponta a ponta do vm40_sync.py com mídia sintética e um Resolve simulado.

Confere a lógica e a precisão, não a API real do Resolve. Precisa de ffmpeg e numpy
(só para GERAR a mídia de teste; o script em si não usa nenhum dos dois).

  python3 testes/teste_vm40_sync.py [--modo 0based|tc] [--manter]
"""
import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile

import numpy as np

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(AQUI))
import vm40_sync as V  # noqa: E402

SR = 48000
FPS = 30000 / 1001.0
PPM_TX2 = 25e-6
INICIO_TX2 = 2.25
CORTE_TX1 = 330.0
SESSAO = 600.0


# ---------------------------------------------------------------- mídia sintética

def voz(seed, dur, f0):
    rng = np.random.default_rng(seed)
    out = np.zeros(int(dur * SR), np.float32)
    t = 0.0
    while t < dur:
        fim = min(dur, t + rng.uniform(1.0, 4.0))
        while t < fim:
            syl = rng.uniform(0.08, 0.3)
            n, i0 = int(syl * SR), int(t * SR)
            if i0 + n > len(out):
                break
            tt = np.arange(n) / SR
            f = f0 * rng.uniform(0.8, 1.25)
            sig = sum(np.sin(2 * np.pi * f * h * tt + rng.uniform(0, 6.28)) / h for h in range(1, 10))
            sig = sig + 0.3 * rng.standard_normal(n)
            out[i0:i0 + n] += (sig * np.hanning(n) * rng.uniform(0.3, 1.0)).astype(np.float32)
            t += syl + rng.uniform(0.01, 0.08)
        t += rng.uniform(0.3, 1.5)
    return out * 0.1


def turnos(seed, dur):
    rng = np.random.default_rng(seed)
    m = np.zeros(int(dur * SR), np.float32)
    t, fala = 0.0, True
    while t < dur:
        d = rng.uniform(5, 15)
        if fala:
            m[int(t * SR):int(min(dur, t + d) * SR)] = 1.0
        t += d
        fala = not fala
    k = np.hanning(int(0.2 * SR)).astype(np.float32)
    return np.convolve(m, k / k.sum(), mode="same").astype(np.float32)


def sala(x, rng):
    y = x.copy()
    for atraso, g in ((0.023, 0.4), (0.047, 0.25), (0.071, 0.15), (0.113, 0.08)):
        n = int(atraso * SR)
        y[n:] += g * x[:-n]
    y = (y + np.roll(y, 1) + np.roll(y, 2)) / 3
    return y * 0.7 + 0.004 * rng.standard_normal(len(y)).astype(np.float32)


def grava_wav(caminho, x, tr=None, data=None, hora=None):
    cmd = ["ffmpeg", "-v", "error", "-f", "f32le", "-ar", str(SR), "-ac", "1", "-i", "-", "-c:a", "pcm_f32le"]
    if tr is not None:
        cmd += ["-write_bext", "1", "-metadata", "time_reference=%d" % tr, "-metadata", "origination_date=" + data,
                "-metadata", "origination_time=" + hora, "-metadata", "originator=VM40 teste"]
    subprocess.run(cmd + ["-y", caminho], input=x.astype("<f4").tobytes(), check=True)


def grava_camera(caminho, est, codec):
    raw = np.stack([est[0], est[1]], 1).astype("<f4").tobytes()
    dur = len(est[0]) / SR
    cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=gray:s=64x36:r=30000/1001:d=%.4f" % dur,
           "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", "-", "-c:v", "libx264", "-bf", "2",
           "-c:a", codec, "-metadata", "creation_time=2026-11-07T13:00:00Z", "-y", caminho]
    subprocess.run(cmd, input=raw, check=True)


def gerar(raiz):
    rng = np.random.default_rng(7)
    A = voz(1, SESSAO, 120) * turnos(11, SESSAO)
    B = voz(2, SESSAO, 210) * (1 - turnos(11, SESSAO) * 0.85)
    ruido = lambda n: 0.0005 * rng.standard_normal(n).astype(np.float32)  # noqa: E731
    tx1 = A + 0.05 * B + ruido(len(A))
    tx2s = B + 0.05 * A + ruido(len(A))
    # TX2 começa 2,25 s depois e tem o relógio 25 ppm mais rápido
    n2 = int((SESSAO - INICIO_TX2 - 1) * SR * (1 + PPM_TX2))
    tau = INICIO_TX2 + np.arange(n2) / (SR * (1 + PPM_TX2))
    tx2 = np.interp(tau, np.arange(len(tx2s)) / SR, tx2s).astype(np.float32)
    cam_sessao = sala(A + B, rng)

    gravacao = os.path.join(raiz, "2026", "11 NOVEMBRO", "07-11 Cliente Teste", "VIDEOS")
    vm = os.path.join(gravacao, "AUDIOS VM40 - 32BITs")
    brutas = os.path.join(gravacao, "BRUTAS")
    outra = os.path.join(raiz, "2026", "11 NOVEMBRO", "01-11 Outro Cliente", "VIDEOS", "AUDIOS VM40 - 32BITs")
    for p in (vm, brutas, outra):
        os.makedirs(p)
    base_tr = 10 * 3600 * SR
    c = int(CORTE_TX1 * SR)
    grava_wav(os.path.join(vm, "TX1_VIDEO1_parte1.wav"), tx1[:c], base_tr, "2026-11-07", "10:00:00")
    grava_wav(os.path.join(vm, "TX1_VIDEO1_parte2.wav"), tx1[c:], base_tr + c, "2026-11-07", "10:05:30")
    grava_wav(os.path.join(vm, "TX2_VIDEO1.wav"), tx2, base_tr + int(INICIO_TX2 * SR), "2026-11-07", "10:00:02")
    open(os.path.join(vm, "._TX1_VIDEO1_parte1.wav"), "wb").write(b"\x00\x05\x16\x07lixo do exFAT")
    grava_wav(os.path.join(outra, "TX1_OUTRO.wav"), voz(99, 200, 150) + ruido(200 * SR), base_tr, "2026-11-01", "10:00:00")

    cams = {  # nome: (início na sessão, duração, codec)
        "IGOR20261107_0001.MP4": (20.0, 120.0, "pcm_s16be"),
        "IGOR20261107_0002.MOV": (200.123, 90.0, "pcm_s16be"),
        "IGOR20261107_0003.MOV": (300.0, 80.0, "pcm_s24be"),
        "IGOR20261107_0004.MP4": (None, 60.0, "pcm_s16be"),
        "IGOR20261107_0005.MP4": (420.5, 60.0, "aac"),
    }
    verdade = {}
    for nome, (t0, dur, codec) in cams.items():
        n = int(dur * SR)
        if t0 is None:
            x = sala(voz(55, dur, 170), rng)
        else:
            i = int(round(t0 * SR))
            x = cam_sessao[i:i + n]
        est = (x, 0.9 * x + 0.002 * rng.standard_normal(n).astype(np.float32))
        grava_camera(os.path.join(brutas, nome), est, codec)
        verdade[nome] = t0
    with open(os.path.join(brutas, "IGOR20261107_0001M01.XML"), "w") as f:
        f.write('<NonRealTimeMeta><CreationDate value="2026-11-07T10:00:20-03:00"/>'
                '<Device manufacturer="Sony" modelName="ILCE-7M5"/></NonRealTimeMeta>')
    musica = os.path.join(raiz, "musica.wav")
    grava_wav(musica, 0.05 * np.sin(2 * np.pi * 220 * np.arange(120 * SR) / SR).astype(np.float32))
    return brutas, vm, verdade, musica


def wav_verdadeiro(arq_original, t_sessao):
    """Tempo (s) dentro do WAV original que corresponde a um instante da sessão."""
    n = os.path.basename(arq_original)
    if n.startswith("TX1_VIDEO1_parte1"):
        return t_sessao
    if n.startswith("TX1_VIDEO1_parte2"):
        return t_sessao - CORTE_TX1
    if n.startswith("TX2"):
        return (t_sessao - INICIO_TX2) * (1 + PPM_TX2)
    raise ValueError(n)


# ---------------------------------------------------------------- Resolve simulado

class MPI:
    def __init__(s, caminho, props):
        s.caminho, s.props = caminho, props

    def GetClipProperty(s, k=None):
        return s.props.get(k) if k else dict(s.props)

    def GetName(s):
        return os.path.basename(s.caminho)


class Item:
    _n = 0

    def __init__(s, mpi, inicio, dur, lo):
        Item._n += 1
        s.mpi, s.inicio, s.dur, s.lo, s.ativo, s.uid = mpi, inicio, dur, lo, True, "it%d" % Item._n

    def GetStart(s): return s.inicio
    def GetEnd(s): return s.inicio + s.dur
    def GetDuration(s): return s.dur
    def GetLeftOffset(s): return s.lo
    def GetRightOffset(s): return int(s.mpi.props.get("Frames", 10 ** 7)) - s.lo - s.dur
    def GetSourceStartFrame(s): return s.lo
    def GetSourceEndFrame(s): return s.lo + s.dur
    def GetMediaPoolItem(s): return s.mpi
    def GetName(s): return s.mpi.GetName()
    def GetClipEnabled(s): return s.ativo
    def GetUniqueId(s): return s.uid

    def SetClipEnabled(s, v):
        s.ativo = bool(v)
        return True


class TL:
    def __init__(s, proj, nome):
        s.proj, s.nome = proj, nome
        s.faixas = {"video": [], "audio": []}

    def GetName(s): return s.nome
    def GetSetting(s, k): return "29.97" if k == "timelineFrameRate" else None
    def GetStartFrame(s): return 108000
    def GetStartTimecode(s): return "01:00:00:00"
    def GetTrackCount(s, t): return len(s.faixas[t])
    def GetTrackName(s, t, i): return s.faixas[t][i - 1]["nome"]
    def GetTrackSubType(s, t, i): return s.faixas[t][i - 1]["sub"]
    def GetIsTrackEnabled(s, t, i): return s.faixas[t][i - 1]["ativa"]
    def GetItemListInTrack(s, t, i): return sorted(s.faixas[t][i - 1]["itens"], key=lambda x: x.inicio)

    def SetTrackEnable(s, t, i, v):
        s.faixas[t][i - 1]["ativa"] = bool(v)
        return True

    def SetTrackName(s, t, i, n):
        s.faixas[t][i - 1]["nome"] = n
        return True

    def AddTrack(s, t, sub=None):
        s.faixas[t].append({"nome": "%s%d" % (t[0].upper(), len(s.faixas[t]) + 1), "sub": sub, "ativa": True, "itens": []})
        return True

    def DeleteClips(s, itens, ripple=False):
        for fx in s.faixas["audio"] + s.faixas["video"]:
            fx["itens"] = [x for x in fx["itens"] if x not in itens]
        return True

    def DuplicateTimeline(s, nome):
        n = TL(s.proj, nome)
        n.faixas = copy.deepcopy(s.faixas)
        # deepcopy copiou os MPI; religa aos originais
        for t in n.faixas:
            for fo, fd in zip(s.faixas[t], n.faixas[t]):
                for io, idd in zip(fo["itens"], fd["itens"]):
                    idd.mpi = io.mpi
        s.proj.timelines.append(n)
        return n


class Pasta:
    def __init__(s, nome):
        s.nome, s.clipes, s.subs = nome, [], []

    def GetName(s): return s.nome
    def GetClipList(s): return list(s.clipes)
    def GetSubFolderList(s): return list(s.subs)


class MP:
    def __init__(s, proj, modo):
        s.proj, s.modo, s.raiz = proj, modo, Pasta("Master")
        s.atual = s.raiz

    def GetRootFolder(s): return s.raiz

    def AddSubFolder(s, pai, nome):
        p = Pasta(nome)
        pai.subs.append(p)
        return p

    def SetCurrentFolder(s, p):
        s.atual = p
        return True

    def ImportMedia(s, caminhos):
        out = []
        for c in caminhos:
            assert os.path.exists(c), c
            i = V.ler_wav(c)
            tr = (i.get("bext") or {}).get("time_reference", 0)
            tcf = int(tr * FPS / i["sr"])
            m = MPI(c, {"File Path": c, "FPS": "29.97", "Type": "Audio", "Audio Ch": str(i["canais"]),
                        "Frames": str(int(i["duracao"] * FPS)), "_tc_frames": tcf,
                        "Start TC": V.tc_de_frames(tcf, 30)})
            s.atual.clipes.append(m)
            out.append(m)
        return out

    def AppendToTimeline(s, infos):
        tl = s.proj.atual
        out = []
        for d in infos:
            m = d["mediaPoolItem"]
            S, E = d["startFrame"], d["endFrame"]
            lo = S - (m.props["_tc_frames"] if s.modo == "tc" else 0)
            dur = E - S + (1 if s.modo == "tc" else 0)       # modo tc: endFrame inclusivo
            if lo < 0 or lo + dur > int(m.props["Frames"]) or dur <= 0:
                return []
            assert d.get("mediaType") == 2
            it = Item(m, d["recordFrame"], dur, lo)
            tl.faixas["audio"][d["trackIndex"] - 1]["itens"].append(it)
            out.append(it)
        return out


class Proj:
    def __init__(s, modo):
        s.timelines, s.mp, s.atual = [], MP(s, modo), None

    def GetName(s): return "Projeto Teste"
    def GetMediaPool(s): return s.mp
    def GetCurrentTimeline(s): return s.atual
    def GetTimelineCount(s): return len(s.timelines)
    def GetTimelineByIndex(s, i): return s.timelines[i - 1]
    def GetSetting(s, k): return "29.97" if k == "timelineFrameRate" else None

    def SetCurrentTimeline(s, t):
        s.atual = t
        return True


class PM:
    def __init__(s, p): s.p = p
    def GetCurrentProject(s): return s.p
    def SaveProject(s): return True


class Res:
    def __init__(s, p): s.pm = PM(p)
    def GetProjectManager(s): return s.pm
    def GetVersionString(s): return "simulado"
    def GetProductName(s): return "DaVinci Resolve Studio (simulado)"


def montar_resolve(brutas, musica, modo):
    proj = Proj(modo)
    tl = TL(proj, "VIDEO 1 - corte final")
    proj.timelines.append(tl)
    proj.atual = tl
    tl.AddTrack("video")
    tl.AddTrack("audio", "stereo")
    tl.AddTrack("audio", "stereo")
    cam = {}
    for n in sorted(os.listdir(brutas)):
        if n.endswith((".MP4", ".MOV")):
            c = os.path.join(brutas, n)
            cam[n] = MPI(c, {"File Path": c, "FPS": "29.97", "Type": "Video + Audio", "Frames": "100000"})
    mus = MPI(musica, {"File Path": musica, "FPS": "29.97", "Type": "Audio", "Frames": "3500"})
    # (câmera, left offset, duração, ajuste do áudio: (início, fim) em frames — J/L cut)
    edicao = [("IGOR20261107_0001.MP4", 300, 450, (0, -15)),
              ("IGOR20261107_0002.MOV", 150, 300, (-15, 0)),
              ("IGOR20261107_0001.MP4", 1800, 600, (0, 0)),
              ("IGOR20261107_0003.MOV", 600, 900, (0, 0)),
              ("IGOR20261107_0004.MP4", 60, 180, (0, 0)),
              ("IGOR20261107_0005.MP4", 90, 450, (0, 0))]
    rec = 108000
    for nome, lo, dur, (ai, af) in edicao:
        tl.faixas["video"][0]["itens"].append(Item(cam[nome], rec, dur, lo))
        tl.faixas["audio"][0]["itens"].append(Item(cam[nome], rec + ai, dur - ai + af, lo + ai))
        rec += dur
    tl.faixas["audio"][1]["itens"].append(Item(mus, 108000, 3000, 0))
    return Res(proj), proj, tl


# ---------------------------------------------------------------- teste

def hash_arvore(pasta):
    h = {}
    for d, _, fs in os.walk(pasta):
        for f in fs:
            p = os.path.join(d, f)
            h[p] = hashlib.sha1(open(p, "rb").read()).hexdigest()
    return h


def main():
    modo = sys.argv[sys.argv.index("--modo") + 1] if "--modo" in sys.argv else "0based"
    tmp = tempfile.mkdtemp(prefix="vm40teste_")
    falhas = []

    def checa(cond, msg):
        print(("  ok   " if cond else "  FALHA ") + msg)
        if not cond:
            falhas.append(msg)

    try:
        ssd = os.path.join(tmp, "EXTREME SSD")
        print("Gerando mídia sintética em", ssd)
        brutas, vm, verdade, musica = gerar(ssd)
        antes = hash_arvore(ssd)
        trabalho = os.path.join(tmp, "trabalho")
        res, proj, tl = montar_resolve(brutas, musica, modo)
        V.resolve = res
        assinatura_original = json.dumps(V.ler_timeline(res, tl, proj)[0]["impressao"])

        assert V.main(["inventario", ssd, "--trabalho", trabalho]) == 0
        inv = V.ler_json(os.path.join(trabalho, "1_inventario.json"))
        nomes = sorted(os.path.basename(w["caminho"]) for w in inv["wavs"])
        checa(not any(n.startswith("._") for n in nomes), "ignora arquivos ._ do exFAT")
        checa(len(inv["pastas_vm40"]) == 2, "acha as 2 pastas VM40")
        w1 = next(w for w in inv["wavs"] if w["caminho"].endswith("parte2.wav"))
        checa(w1["inicio"].startswith("2026-11-07T10:05:30"), "horário BWF lido (TimeReference)")
        checa(w1["tipo"] == "float" and w1["bits"] == 32, "WAV float 32 reconhecido")
        checa(w1["tx"] == "TX1", "transmissor pelo nome")

        por_trecho = "--por-trecho" in sys.argv
        if por_trecho:
            V.salvar_json(os.path.join(trabalho, "config_vm40.json"), {"deriva": "por-trecho"})
        assert V.main(["timeline", "--trabalho", trabalho]) == 0
        assert V.main(["analisar", "--trabalho", trabalho]) == 0
        plano = V.ler_json(os.path.join(trabalho, "3_plano.json"))
        cams = plano["cameras"]
        for nome, t0 in verdade.items():
            r = next(v for k, v in cams.items() if k.endswith(nome))
            if t0 is None:
                checa(not r["matches"], "%s sem correspondência" % nome)
                continue
            for m in r["matches"]:
                t_meio = (m["cobre"][0] + m["cobre"][1]) / 2
                V_d = wav_verdadeiro(m["wav"], t0 + t_meio) - t_meio
                erro = 1000 * (m["d"] + m["incl"] * (t_meio - m["t_ref"]) - V_d)
                tol = 3.0 if nome.endswith("0005.MP4") else 0.1
                checa(abs(erro) < tol, "%s × %s: offset %.6f s, erro %.3f ms, %s (z=%s r=%s)" % (
                    nome, os.path.basename(m["wav"]), m["d"], erro, m["classe"], m["grosseira"]["z"], m["fina"]["r_fina"]))
                if "TX2" in m["wav"]:
                    checa(abs(m["incl"] - PPM_TX2) < 8e-6, "%s: deriva TX2 medida %.1f ppm (real 25)" % (nome, 1e6 * m["incl"]))
            esperado = 3 if nome.endswith("0003.MOV") else 2
            checa(len(r["matches"]) == esperado, "%s: %d WAVs casados (esperado %d)" % (nome, len(r["matches"]), esperado))
            checa(not any("OUTRO" in m["wav"] for m in r["matches"]), "%s: não casa com a gravação de outro cliente" % nome)
        seg4 = next(s for s in plano["segmentos"] if s["arquivo"].endswith("0003.MOV"))
        checa(len([p for p in seg4["pecas"] if "TX1" in p["faixa"]]) == 2, "trecho que atravessa a divisão do TX1 vira 2 peças")
        checa(plano["desativar"]["faixas"] == [] and len(plano["desativar"]["clipes"]) == 5,
              "A1 tem clipe sem VM40: desativa 5 clipes um a um, não a faixa (%s)" % plano["desativar"])
        checa(any("J/L" in p for p in plano["pendencias"]), "J/L cut sinalizado")
        checa(any("0004" in p and "sem correspondência" in p for p in plano["pendencias"]), "câmera sem par sinalizada")

        checa(V.main(["aplicar", "--trabalho", trabalho]) == 1, "aplicar sem --confirmo é recusado")
        assert V.main(["aplicar", "--confirmo", "--trabalho", trabalho]) == 0
        ap = V.ler_json(os.path.join(trabalho, "4_aplicado.json"))
        checa(not ap["erros"], "nenhum erro ao aplicar %s" % ap["erros"])
        nova = next(t for t in proj.timelines if t.GetName() == "VIDEO 1 - corte final - VM40")
        checa(json.dumps(V.ler_timeline(res, tl, proj)[0]["impressao"]) == assinatura_original
              and len(tl.faixas["audio"]) == 2, "timeline original intacta")
        checa(nova.faixas["audio"][1]["ativa"] and all(i.ativo for i in nova.faixas["audio"][1]["itens"]), "música (A2) intacta")
        a1 = nova.faixas["audio"][0]["itens"]
        checa(len(a1) == 6, "clipes da câmera mantidos (não apagados)")
        checa([i.ativo for i in sorted(a1, key=lambda i: i.inicio)] == [False, False, False, False, True, False],
              "só o clipe sem VM40 ficou ativo")
        # posição final de cada peça contra a verdade
        manif = {}
        if ap["pasta_copias"]:
            for m in V.ler_json(os.path.join(ap["pasta_copias"], "_origem_das_copias.json")):
                manif[m["copia"]] = m
        piores = 0.0
        for fx in nova.faixas["audio"][2:]:
            for it in fx["itens"]:
                arq = it.mpi.caminho
                orig = manif[arq]["original"] if arq in manif else arq
                c0 = manif[arq]["amostra_inicial"] if arq in manif else 0
                meio = it.dur / 2.0 / FPS                       # mede no meio da peça
                u = c0 / SR + it.lo / FPS + meio
                seg = next(s for s in plano["segmentos"] for p in s["pecas"]
                           if p["rec"] == it.inicio and p["faixa"] == fx["nome"])
                t_cam = seg["s0"] + (it.inicio - seg["rec"]) / FPS + meio
                cam = os.path.basename(seg["arquivo"])
                erro = 1000 * (u - wav_verdadeiro(orig, verdade[cam] + t_cam))
                tol = 3.0 if cam.endswith("0005.MP4") else (1.5 if ("TX2" in orig and not por_trecho) else 0.1)
                tol = max(tol, 5.0) if arq == orig else tol      # original sem recorte: resto ≤ 5 ms
                piores = max(piores, abs(erro)) if not cam.endswith("0005.MP4") else piores
                checa(abs(erro) < tol, "posição final %s → %s: erro %.3f ms" % (cam, os.path.basename(arq), erro))
        print("  pior erro (PCM): %.3f ms" % piores)
        depois = hash_arvore(ssd)
        novos = sorted(set(depois) - set(antes))
        checa(all(antes[p] == depois[p] for p in antes), "nenhum arquivo original alterado ou removido")
        checa(all("VM40 SINCRONIZADO" in p for p in novos), "arquivos novos só na pasta nova (%d)" % len(novos))
        checa(not any(V.dentro(p, vm) for p in novos), "nada criado dentro da pasta original do VM40")
        rel = open(os.path.join(trabalho, "5_relatorio.md"), encoding="utf-8").read()
        checa("Erro medido" in rel, "relatório final escrito")
        checa("### Problemas na verificação\n\n- nenhum" in rel, "verificação sem problemas")
        print()
        print("\n".join(l for l in rel.splitlines() if l.startswith("| ") and "ms |" in l))
    finally:
        if "--manter" in sys.argv:
            print("Mídia de teste mantida em", tmp)
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    print()
    print("RESULTADO (%s%s): %s" % (modo, ", deriva por trecho" if "--por-trecho" in sys.argv else "",
                                     "OK" if not falhas else "%d FALHAS" % len(falhas)))
    return 1 if falhas else 0


if __name__ == "__main__":
    sys.exit(main())

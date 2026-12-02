"""Fonte RDS (slots reais do Raul) para o agendas_pgmed -- mesma fonte do agendas-pac-real.

Antes, este dashboard lia so a planilha checklist-captacao.xlsx. Agora, para as
datas de 01/09/2026 ate a ultima data da planilha, a capacidade (slots) vem do
RDS (dados-fonte/checklist_real.json) COM as regras temporarias de Campinas e
Brasilia (agendas-pac-real/pipeline/regra_slots_cps.py e regra_slots_bsb.py, com
interruptor "ativa" nos .json). Datas antes do RDS ficam como a planilha.
Sem o json do RDS, tudo continua vindo da planilha (plano B).

Mapeamento: slots previstos = regulares; overbooking = buffer + extras (ConsultaJa);
slots totais = total do RDS (regulares + buffer + extras, ja com a regra
temporaria). Receita esperada = ticket medio x slots totais (como o RDS calcula),
recalculada quando a regra muda o total; valor agendado e a cobrar vem do RDS.

"E paga?" (mantida em 24/11/2026): TODAS pagas, exceto "Pediatria" (mesma regra de 29/09/2026;
comparacao por prefixo, nao pega Neuropediatria). PENDENCIA: usuario vai confirmar se a excecao deve incluir
Neuropediatria/Psicopediatria. Vale para Out./Nov./Dez.; Set. e antes seguem as marcacoes da planilha).
"""
from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from config import AGENDAS_PAC_REAL_PIPELINE_DIR
from transform_ocupacao import _norm, _resolve_agendamentos

MESES_PAGAS_RDS = ("10", "11", "12")  # meses em que "E paga?" nao vem preenchido na planilha


def _regras():
    p = str(AGENDAS_PAC_REAL_PIPELINE_DIR)
    if p not in sys.path:
        sys.path.insert(0, p)
    from regra_slots_cps import aplicar as cps
    from regra_slots_bsb import aplicar as bsb
    return cps, bsb


def _unica():
    """Regra UNICA de slots (01/12/2026, agendas-pac-real/pipeline/regra_slots_unica.py): config se ativa, senao None.
    Ativa = vale para todas as filiais e todo o historico, so regulares (previstos = total, overbooking = 0).
    Desligar: "ativa": false em regras_slots_unica.json (volta a CPS/BSB como era)."""
    p = str(AGENDAS_PAC_REAL_PIPELINE_DIR)
    if p not in sys.path:
        sys.path.insert(0, p)
    try:
        import regra_slots_unica as u
    except ImportError:
        return None, None
    cfg = u.carregar()
    return (u, cfg) if cfg is not None else (None, None)


def inicio_rds(json_path: Path) -> datetime:
    """Primeira data coberta pelo RDS (janela do json; anda 1 mes por mes). Nunca antes de 01/09/2026."""
    janela = json.loads(Path(json_path).read_text(encoding="utf-8")).get("janela") or {}
    try:
        ini = datetime.strptime(str(janela.get("ini"))[:10], "%Y-%m-%d")
    except ValueError:
        ini = datetime(2026, 9, 1)
    return max(ini, datetime(2026, 9, 1))


def _cps_planilha(curso: str, turma_full: str, modulo: str, iso: str) -> int | None:
    """Regulares de CPS (tabela regras_agenda_cps_v3_4 final) para linha da planilha; None = sem regra."""
    p = str(AGENDAS_PAC_REAL_PIPELINE_DIR)
    if p not in sys.path:
        sys.path.insert(0, p)
    import regra_slots_cps as c
    cfg = c._carregar()
    if cfg is None or iso < (cfg.get("a_partir_de") or ""):
        return None
    return c.regulares_novos({"especialidade": curso, "turma": turma_full, "modulo": modulo}, cfg)


def regra_unica_planilha(rows: list[list], warnings: list[str]) -> list[list]:
    """Aplica a regra unica as linhas da PLANILHA (datas antes do RDS): sp = st = regulares da tabela, se = 0.
    Sem regra (Derm One, M1/M20, Online, curso fora da tabela) a linha fica como a planilha."""
    u, cfg = _unica()
    if u is None:
        return rows
    ini = cfg.get("a_partir_de") or ""
    saida, n, antes, depois = [], 0, 0, 0
    for r in rows:
        m = u._RE_TURMA.match(str(r[0]).strip())
        iso = _dt(r[3]).strftime("%Y-%m-%d")
        v = u.regulares(cfg, m.group(2), m.group(1), m.group(3), r[2]) if m and iso >= ini else None
        if m and m.group(2) == "CPS":  # Campinas: regra propria (regras_slots_cps.json), tambem no historico
            v = _cps_planilha(m.group(1), str(r[0]).strip(), r[2], iso)
        if v is None:
            saida.append(r)
            continue
        n += 1
        antes += int(r[6] or 0)
        depois += v
        saida.append([r[0], r[1], r[2], r[3], v, 0, v, r[7]])
    warnings.append(f"REGRA UNICA nas linhas da planilha (antes do RDS): {n} praticas, {antes} -> {depois} slots.")
    return saida


def _dt(s: str) -> datetime:
    return datetime.strptime(s, "%d/%m/%Y")


def carregar_rds(json_path: Path, warnings: list[str]) -> dict[tuple[str, str], dict]:
    """(turma, 'dd/mm/YYYY') -> pratica do RDS ja com as regras temporarias."""
    dados = json.loads(Path(json_path).read_text(encoding="utf-8"))
    originais = dados.get("linhas", [])
    u, cfg = _unica()
    if u is not None:
        novas = u.aplicar(originais, warnings)  # so regulares: previstos = total, overbooking = 0
        cps, _bsb = _regras()
        novas = cps(novas, warnings)  # Campinas: regra propria sobrescreve so as linhas de CPS
    else:
        cps, bsb = _regras()
        novas = bsb(cps(originais, warnings), warnings)
    out: dict[tuple[str, str], dict] = {}
    for o, n in zip(originais, novas):
        data = datetime.strptime(str(o["data_pratica"])[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
        total = int(n.get("total_real") or 0)
        buf = int(n.get("buf_reais") or 0)
        ext = int(n.get("extras_cj") or 0)
        ticket = o.get("ticket_medio")
        rec = int(o.get("receita_esperada") or 0)
        if total != int(o.get("total_real") or 0) and ticket:
            rec = round(float(ticket) * total)  # regra temporaria mudou o total
        out[(str(o["turma"]).strip(), data)] = {
            "turma": str(o["turma"]).strip(), "unidade": o["unidade"], "modulo": str(o.get("modulo") or "").strip(),
            "data": data, "sp": total if u is not None else total - buf - ext, "se": 0 if u is not None else buf + ext, "st": total,
            "receita_esperada": rec, "valor_agendado": int(o.get("receita_agendada") or 0),
            "a_cobrar": int(o.get("a_cobrar") or 0),
        }
    return out


def mesclar_raw(rows_xlsx: list[list], rds: dict, ini: datetime, attendance, warnings: list[str]) -> list[list]:
    """Troca, na janela [ini, ultima data da planilha], as linhas da planilha pelas do RDS."""
    fim = max(_dt(r[3]) for r in rows_xlsx)
    antigo_ag = {(r[0], r[3]): r[7] for r in rows_xlsx}
    mantidas = regra_unica_planilha([r for r in rows_xlsx if _dt(r[3]) < ini], warnings)
    novas, warned = [], set()
    sem_rds = sum(1 for r in rows_xlsx if ini <= _dt(r[3]) <= fim and (r[0], r[3]) not in rds)
    for (turma, data), p in rds.items():
        if not (ini <= _dt(data) <= fim):
            continue
        ag = _resolve_agendamentos(antigo_ag.get((turma, data), 0), turma, data, attendance, warnings, warned)
        novas.append([turma, p["unidade"], p["modulo"], data, p["sp"], p["se"], p["st"], ag])
    warnings.append(
        f"RDS: {len(novas)} praticas do RDS (de {ini:%d/%m/%Y} a {fim:%d/%m/%Y}) no lugar das da planilha; "
        f"{len(mantidas)} da planilha antes do RDS; {sem_rds} linhas da planilha sem correspondente no RDS (descartadas)."
    )
    # AVISO combinado com o usuario (24/11/2026): a regra e temporaria e o RDS so e usado ate a ultima data da
    # planilha. Perto desse limite, lembrar de decidir se estende (o RDS tem dados ate mar/27).
    if date.today() >= (fim - timedelta(days=10)).date():
        warnings.append(
            f"AVISO: a planilha checklist-captacao termina em {fim:%d/%m/%Y}; o agendas_pgmed so mostra datas ate la "
            "(o RDS do Raul tem praticas ate mar/2027). Se o Raul ainda NAO atualizou a regra, decidir se estende o "
            "agendas_pgmed ate mar/27 (testar filtros de mes com 2027) ou se a planilha ganha as abas novas."
        )
    return mantidas + sorted(novas, key=lambda r: (_dt(r[3]), r[0]))


def pagas_publicadas(html_path: Path, warnings: list[str]) -> dict:
    """PAGAS_DATA que ja esta no index.html (antes de regravar). Vazio se nao der para ler (formato inesperado)."""
    import re
    try:
        for ln in Path(html_path).read_text(encoding="utf-8").splitlines():
            if ln.startswith("const PAGAS_DATA = "):
                return json.loads(re.sub(r";\s*$", "", ln[len("const PAGAS_DATA = "):]))
    except (OSError, ValueError):
        pass
    warnings.append("AVISO: nao consegui ler PAGAS_DATA do index.html atual -- meses fora da janela do RDS nao serao congelados.")
    return {}


def congelar_pagas(pagas: dict, novas_rds: dict, antigas: dict, warnings: list[str]) -> dict:
    """CONGELA as Turmas Pagas dos meses que o RDS nao cobre mais (a janela do RDS anda 1 mes por mes).
    Para cada mes de MESES_PAGAS_RDS (Out/Nov/Dez): se o RDS trouxe o mes, vale o RDS (recalculado); se nao trouxe
    e o index.html ja publicado tinha o mes, mantem o que estava publicado (a planilha nao tem "E paga?" nesses meses)."""
    for mm in MESES_PAGAS_RDS:
        if mm in novas_rds or mm not in antigas:
            continue
        pagas[mm] = antigas[mm]
        warnings.append(
            f"Turmas Pagas de {mm}/2026: mes fora da janela do RDS -- CONGELADO com o valor ja publicado "
            f"({len(antigas[mm])} turmas)."
        )
    return pagas


def pagas_rds(rds: dict, fim_planilha: datetime, attendance, warnings: list[str]) -> dict[str, list[dict]]:
    """Turmas pagas (Out./Nov./Dez.) a partir do RDS: todas, exceto Pediatria (regra de 29/09/2026,
    mantida pelo usuario em 24/11/2026; pendencia: confirmar se Neuropediatria/Psicopediatria tambem)."""
    data: dict[str, dict[str, dict]] = {}
    warned: set[str] = set()
    for (turma, dstr), p in sorted(rds.items(), key=lambda kv: (_dt(kv[0][1]), kv[0][0])):
        d = _dt(dstr)
        mm = f"{d.month:02d}"
        if mm not in MESES_PAGAS_RDS or d.year != 2026 or d > fim_planilha:
            continue
        if _norm(turma).startswith("pediatria"):
            continue
        t = data.setdefault(mm, {}).setdefault(turma, {
            "turma": turma, "unidade": p["unidade"], "modulos": [], "sp": 0, "se": 0, "st": 0, "ag": 0, "n": 0,
            "valor": None, "valor60": None, "receita_esperada": 0, "valor_agendado": 0, "a_cobrar": 0})
        if p["modulo"] and p["modulo"] not in t["modulos"]:
            t["modulos"].append(p["modulo"])
        t["sp"] += p["sp"]
        t["se"] += p["se"]
        t["st"] += p["st"]
        t["ag"] += _resolve_agendamentos(0, turma, dstr, attendance, warnings, warned)
        t["n"] += 1
        t["receita_esperada"] += p["receita_esperada"]
        t["valor_agendado"] += p["valor_agendado"]
        t["a_cobrar"] += p["a_cobrar"]
    return {mm: list(v.values()) for mm, v in data.items()}

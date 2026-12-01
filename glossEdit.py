#!/usr/bin/env python3
"""
Glossario Acronimi - v6

- Finder realtime con ricerca fuzzy (nome, significato, descrizione)
- Selezione dei risultati con le frecce ↑/↓
- Descrizioni multilinea (paragrafi, elenchi, blocchi di codice)
- Salvataggio in Markdown con indice cliccabile automatico
- Commit + push Git automatici (con retry del push)
- File leggibile anche senza il programma

Uso:
    python glossEdit.py [--file PERCORSO] [--no-git]

Formato Markdown:

# Glossario Acronimi

## Indice
- [API](#api)

---

## API
**Significato:** Application Programming Interface

Descrizione multilinea...

---
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

if os.name == "nt":
    import msvcrt
else:
    import select
    import termios
    import tty

SCRIPT_DIR = Path(__file__).resolve().parent
GLOSSARIO_FILE = SCRIPT_DIR / "glossario.md"

MAX_RESULTS = 8
GIT_TIMEOUT = 60  # secondi

TITOLO = "# Glossario Acronimi"
NOME_INDICE = "indice"  # "## Indice" è riservato alla tabella dei contenuti
MARCATORE_SIGNIFICATO = "**Significato:**"


# ── Modello dati ───────────────────────────────────────────────────────────────

@dataclass
class Voce:
    nome: str
    significato: str = ""
    descrizione: str = ""


@dataclass(frozen=True)
class Modifica:
    tipo: str  # 'aggiunta' | 'modifica' | 'eliminazione' | 'rinomina'
    nome: str
    dettaglio: str = ""


def chiave(nome: str) -> str:
    """Identità di una voce: 'API', 'api' e 'Api' sono la stessa voce."""
    return nome.strip().casefold()


def normalizza_nome(testo: str) -> str:
    """'api' -> 'API'; se c'è almeno una maiuscola ('NoSQL', 'iOS') resta com'è."""
    testo = testo.strip()
    return testo if any(c.isupper() for c in testo) else testo.upper()


def valida_nome(nome: str) -> Optional[str]:
    if not nome:
        return "Il nome non può essere vuoto."
    if chiave(nome) == NOME_INDICE:
        return f"'{nome}' è un nome riservato."
    if nome.startswith("#"):
        return "Il nome non può iniziare con '#'."
    return None


# ── Markdown: parsing e rendering (funzioni pure) ─────────────────────────────

_RE_FENCE = re.compile(r"^\s{0,3}(```|~~~)")


def ancora(testo: str) -> str:
    """Anchor GitHub-style."""
    testo = testo.lower().strip()
    testo = re.sub(r"[^\w\s-]", "", testo)
    return testo.replace(" ", "-")


def _con_stato_blocco(righe: list[str]) -> Iterator[tuple[str, bool]]:
    """Per ogni riga indica se è dentro un blocco di codice recintato (```)."""
    dentro = False
    for riga in righe:
        if _RE_FENCE.match(riga):
            dentro = not dentro
            yield riga, True
        else:
            yield riga, dentro


def _proteggi_descrizione(testo: str) -> str:
    """Evita che una riga '## ...' nella descrizione venga letta come nuova voce."""
    righe = testo.split("\n")
    out = [
        "\\" + riga if (not dentro and riga.startswith("## ")) else riga
        for riga, dentro in _con_stato_blocco(righe)
    ]
    if sum(1 for r in righe if _RE_FENCE.match(r)) % 2:  # blocco di codice rimasto aperto
        out.append("```")
    return "\n".join(out)


def _ripristina_descrizione(righe: list[str]) -> list[str]:
    return [
        riga[1:] if (not dentro and riga.startswith("\\## ")) else riga
        for riga, dentro in _con_stato_blocco(righe)
    ]


def _voce_da_blocco(titolo: str, righe: list[str]) -> Voce:
    i = 0
    while i < len(righe) and not righe[i].strip():
        i += 1

    significato = ""
    if i < len(righe) and righe[i].startswith(MARCATORE_SIGNIFICATO):
        significato = righe[i][len(MARCATORE_SIGNIFICATO):].strip()
        i += 1

    resto = righe[i:]
    while resto and not resto[0].strip():
        resto.pop(0)
    while resto and not resto[-1].strip():
        resto.pop()
    if resto and resto[-1].strip() == "---":  # solo il separatore finale
        resto.pop()

    descrizione = "\n".join(_ripristina_descrizione(resto)).rstrip()
    return Voce(titolo, significato, descrizione)


def parse_markdown(testo: str) -> tuple[list[Voce], list[str]]:
    """Ritorna (voci, avvisi)."""
    righe = testo.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    blocchi: list[tuple[str, list[str]]] = []
    corrente: Optional[list[str]] = None

    for riga, dentro in _con_stato_blocco(righe):
        titolo = riga[3:].strip() if (not dentro and riga.startswith("## ")) else ""
        if titolo:
            if chiave(titolo) == NOME_INDICE:
                corrente = None
            else:
                corrente = []
                blocchi.append((titolo, corrente))
        elif corrente is not None:
            corrente.append(riga)

    voci: dict[str, Voce] = {}
    avvisi: list[str] = []
    for titolo, righe_blocco in blocchi:
        voce = _voce_da_blocco(titolo, righe_blocco)
        k = chiave(titolo)
        if k in voci:
            avvisi.append(f"voce duplicata '{titolo}' nel file: le due sono state unite.")
            prima = voci[k]
            prima.significato = prima.significato or voce.significato
            prima.descrizione = "\n\n".join(
                p for p in (prima.descrizione, voce.descrizione) if p
            )
        else:
            voci[k] = voce
    return list(voci.values()), avvisi


def render_markdown(voci: list[Voce]) -> str:
    voci = sorted(voci, key=lambda v: v.nome.casefold())

    usate: dict[str, int] = {}
    indice = []
    for v in voci:
        base = ancora(v.nome)
        n = usate.get(base, 0)  # come GitHub: duplicati -> slug, slug-1, slug-2...
        usate[base] = n + 1
        indice.append(f"- [{v.nome}](#{base if n == 0 else f'{base}-{n}'})\n")

    parti = [f"{TITOLO}\n\n", "## Indice\n\n", *indice, "\n---\n"]
    for v in voci:
        parti.append(f"\n## {v.nome}\n")
        parti.append(f"{MARCATORE_SIGNIFICATO} {v.significato.strip()}".rstrip() + "\n\n")
        if v.descrizione.strip():
            parti.append(_proteggi_descrizione(v.descrizione.strip("\n").rstrip()) + "\n\n")
        parti.append("---\n")
    return "".join(parti)


# ── Glossario (I/O) ────────────────────────────────────────────────────────────

class Glossario:
    def __init__(self, percorso: Path):
        self.percorso = percorso
        self._voci: dict[str, Voce] = {}
        self._newline = "\n"

    def __len__(self) -> int:
        return len(self._voci)

    def __contains__(self, nome: str) -> bool:
        return chiave(nome) in self._voci

    def get(self, nome: str) -> Optional[Voce]:
        return self._voci.get(chiave(nome))

    def ordinate(self) -> list[Voce]:
        return sorted(self._voci.values(), key=lambda v: v.nome.casefold())

    def aggiungi(self, voce: Voce) -> None:
        self._voci[chiave(voce.nome)] = voce

    def elimina(self, nome: str) -> None:
        del self._voci[chiave(nome)]

    def rinomina(self, vecchio: str, nuovo: str) -> None:
        voce = self._voci.pop(chiave(vecchio))
        voce.nome = nuovo
        self._voci[chiave(nuovo)] = voce

    def carica(self) -> list[str]:
        if not self.percorso.exists():
            return []
        raw = self.percorso.read_bytes()
        # Conserva lo stile di fine riga del file, per non generare diff inutili in Git.
        self._newline = "\r\n" if b"\r\n" in raw else "\n"
        voci, avvisi = parse_markdown(raw.decode("utf-8-sig"))
        self._voci = {chiave(v.nome): v for v in voci}
        return avvisi

    def salva(self) -> None:
        """Scrittura atomica: un crash a metà non può corrompere il glossario."""
        testo = render_markdown(self.ordinate())
        tmp = self.percorso.with_name(self.percorso.name + ".tmp")
        with open(tmp, "w", encoding="utf-8", newline=self._newline) as f:
            f.write(testo)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.percorso)


# ── Ricerca fuzzy ──────────────────────────────────────────────────────────────

def _piega(testo: str) -> str:
    """Minuscolo e senza accenti, per confronti tolleranti."""
    scomposto = unicodedata.normalize("NFD", testo.casefold())
    return "".join(c for c in scomposto if not unicodedata.combining(c))


def _sottosequenza(q: str, s: str) -> bool:
    it = iter(s)
    return all(c in it for c in q)


def punteggio(q: str, voce: Voce) -> Optional[int]:
    """Più basso = migliore. None = nessuna corrispondenza. `q` è già "piegata"."""
    if not q:
        return 0
    nome = _piega(voce.nome)
    if nome == q:
        return 0
    if nome.startswith(q):
        return 1
    if q in nome:
        return 2
    if _sottosequenza(q.replace(" ", ""), nome):
        return 3
    parole = q.split()
    if all(p in _piega(voce.significato) for p in parole):
        return 4
    descrizione = _piega(voce.descrizione)
    if all(p in descrizione for p in parole):
        return 5
    return None


def cerca(glossario: Glossario, query: str) -> list[Voce]:
    q = _piega(query.strip())
    trovate = []
    for voce in glossario.ordinate():  # ordine alfabetico, mantenuto a parità di punteggio
        p = punteggio(q, voce)
        if p is not None:
            trovate.append((p, voce))
    trovate.sort(key=lambda x: x[0])
    return [v for _, v in trovate]


# ── Git ────────────────────────────────────────────────────────────────────────

class ErroreGit(Exception):
    pass


def _git(args: list[str], cwd: Path, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
    try:
        r = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},  # niente prompt invisibili
        )
    except FileNotFoundError:
        raise ErroreGit("git non è installato o non è nel PATH") from None
    except subprocess.TimeoutExpired:
        raise ErroreGit(f"git {args[0]}: timeout dopo {GIT_TIMEOUT}s") from None

    if r.returncode not in ok:
        dettaglio = (r.stderr or r.stdout).strip()
        msg = f"git {args[0]} fallito (codice {r.returncode})"
        raise ErroreGit(f"{msg}\n{dettaglio}" if dettaglio else msg)
    return r


def _indenta(testo: str) -> str:
    return "\n".join(f"    {riga}" for riga in testo.splitlines())


def stato_git(cwd: Path) -> Optional[str]:
    """None se git è utilizzabile, altrimenti il motivo."""
    try:
        r = _git(["rev-parse", "--is-inside-work-tree"], cwd, ok=(0, 128))
    except ErroreGit as e:
        return str(e)
    if r.returncode != 0 or r.stdout.strip() != "true":
        return "la cartella del glossario non è in un repository git"
    return None


def commit_da_inviare(cwd: Path) -> int:
    try:
        r = _git(["rev-list", "--count", "@{u}..HEAD"], cwd, ok=(0, 128))
    except ErroreGit:
        return 0
    return int(r.stdout.strip() or 0) if r.returncode == 0 else 0


_PLURALI = {
    "aggiunta": ("aggiunta", "aggiunte"),
    "modifica": ("modifica", "modifiche"),
    "eliminazione": ("eliminazione", "eliminazioni"),
    "rinomina": ("rinomina", "rinomine"),
}


def _descrivi(m: Modifica) -> str:
    if m.tipo == "aggiunta":
        return f"Aggiunta acronimo '{m.nome}'"
    if m.tipo == "modifica":
        return f"Modifica '{m.nome}': {m.dettaglio}"
    if m.tipo == "rinomina":
        return f"Rinomina '{m.nome}' in '{m.dettaglio}'"
    return f"Eliminazione acronimo '{m.nome}'"


def messaggio_commit(modifiche: list[Modifica]) -> tuple[str, str]:
    """Ritorna (oggetto, corpo)."""
    if len(modifiche) == 1:
        return _descrivi(modifiche[0]), ""
    parti = []
    for tipo, (sing, plur) in _PLURALI.items():
        n = sum(1 for m in modifiche if m.tipo == tipo)
        if n:
            parti.append(f"{n} {sing if n == 1 else plur}")
    corpo = "\n".join(f"- {_descrivi(m)}" for m in modifiche)
    return "Glossario: " + ", ".join(parti), corpo


def sincronizza_git(cwd: Path, file: Path, modifiche: list[Modifica]) -> bool:
    """
    Commit (solo del file del glossario) e push.
    Ritorna False se il commit non è andato a buon fine: le modifiche restano
    in coda e verranno riprovate. Un push fallito NON ripete il commit: il
    commit locale è salvo e il push viene ritentato alla sincronizzazione successiva.
    """
    oggetto, corpo = messaggio_commit(modifiche)
    committato = False
    try:
        _git(["add", "--", str(file)], cwd)
        diff = _git(["diff", "--cached", "--quiet", "--", str(file)], cwd, ok=(0, 1))
        if diff.returncode == 1:
            comando = ["commit", "-m", oggetto]
            if corpo:
                comando += ["-m", corpo]
            _git(comando + ["--", str(file)], cwd)  # solo il glossario, nient'altro
            committato = True
        else:
            print("\n  ℹ Nessuna modifica effettiva da registrare.")
    except ErroreGit as e:
        print(f"\n  ⚠ Errore Git:\n{_indenta(str(e))}")
        return False

    try:
        if committato or commit_da_inviare(cwd) > 0:
            _git(["push"], cwd)
            print(f"\n  ↑ Push completato" + (f": {oggetto}" if committato else "."))
    except ErroreGit as e:
        print(f"\n  ⚠ Push non riuscito (il commit è salvo in locale):\n{_indenta(str(e))}")
        print("    Verrà ritentato al prossimo salvataggio, oppure esegui 'git push'.")
    return True


class Sessione:
    """Tiene le modifiche in attesa di commit e sa come sincronizzarle."""

    def __init__(self, file: Path, usa_git: bool):
        self.file = file
        self.cwd = file.parent
        self.modifiche: list[Modifica] = []
        self.git_attivo = False

        if not usa_git:
            return
        motivo = stato_git(self.cwd)
        if motivo:
            print(f"\n  ℹ Git disattivato: {motivo}")
            return
        self.git_attivo = True
        n = commit_da_inviare(self.cwd)
        if n:
            print(f"\n  ℹ {n} commit non ancora inviato/i: partiranno al prossimo push.")

    def sincronizza(self) -> None:
        if self.git_attivo and self.modifiche:
            if sincronizza_git(self.cwd, self.file, self.modifiche):
                self.modifiche.clear()


# ── Terminale: input ───────────────────────────────────────────────────────────

UP, DOWN, ENTER, ESC, BACKSPACE = "UP", "DOWN", "ENTER", "ESC", "BACKSPACE"

if os.name == "nt":

    _SPECIALI = {"H": UP, "P": DOWN}

    @contextmanager
    def modalita_tasti():
        yield

    def tasto_pronto() -> bool:
        return msvcrt.kbhit()

    def leggi_tasto() -> str:
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            return _SPECIALI.get(msvcrt.getwch(), "")
        if ch == "\r":
            return ENTER
        if ch == "\x1b":
            return ESC
        if ch in ("\x08", "\x7f"):
            return BACKSPACE
        if ch == "\x03":
            raise KeyboardInterrupt
        return ch

else:

    @contextmanager
    def modalita_tasti():
        fd = sys.stdin.fileno()
        vecchi = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)  # Ctrl+C continua a funzionare
            yield
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, vecchi)

    def tasto_pronto() -> bool:
        return bool(select.select([sys.stdin.fileno()], [], [], 0)[0])

    def _byte(fd: int, timeout: float) -> bytes:
        if not select.select([fd], [], [], timeout)[0]:
            return b""
        return os.read(fd, 1)

    def leggi_tasto() -> str:
        fd = sys.stdin.fileno()
        b = os.read(fd, 1)
        if not b:
            return ESC  # EOF
        if b == b"\x1b":
            if _byte(fd, 0.05) not in (b"[", b"O"):
                return ESC
            while True:  # consuma la sequenza fino al byte finale
                x = _byte(fd, 0.05)
                if not x:
                    return ""
                if 0x40 <= x[0] <= 0x7E:
                    return {b"A": UP, b"B": DOWN}.get(x, "")
        if b in (b"\r", b"\n"):
            return ENTER
        if b in (b"\x7f", b"\x08"):
            return BACKSPACE
        if b == b"\x04":
            return ESC
        c = b[0]
        extra = 1 if 0xC0 <= c < 0xE0 else 2 if 0xE0 <= c < 0xF0 else 3 if c >= 0xF0 else 0
        while len(b) < extra + 1:
            altro = os.read(fd, 1)
            if not altro:
                break
            b += altro
        return b.decode("utf-8", errors="ignore")


def abilita_ansi() -> None:
    if os.name == "nt":
        os.system("")  # abilita le sequenze ANSI nella console di Windows


def larghezza_terminale() -> int:
    return max(40, shutil.get_terminal_size((80, 24)).columns - 1)


def taglia(testo: str, larghezza: int) -> str:
    return testo if len(testo) <= larghezza else testo[: larghezza - 1] + "…"


# ── Finder ─────────────────────────────────────────────────────────────────────

@dataclass
class Scelta:
    tipo: str  # 'apri' | 'nuova'
    voce: Optional[Voce] = None
    nome: str = ""


def _elementi(g: Glossario, query: str) -> list[Optional[Voce]]:
    """Risultati della ricerca + (se serve) la riga 'Aggiungi', rappresentata da None."""
    elementi: list[Optional[Voce]] = list(cerca(g, query))
    if query.strip() and query not in g:
        elementi.append(None)
    return elementi


def costruisci_blocco(
    query: str,
    elementi: list[Optional[Voce]],
    sel: int,
    top: int,
    visibili: int,
    totale: int,
) -> list[str]:
    larg = larghezza_terminale()
    sep = "─" * min(60, larg - 2)

    righe = [taglia(f"  Cerca: {query}\u258c", larg), f"  {sep}"]

    for i in range(top, min(top + visibili, len(elementi))):
        voce = elementi[i]
        if voce is None:
            testo = f"+ Aggiungi '{normalizza_nome(query)}' come nuova voce"
        else:
            testo = f"{voce.nome:<12} {voce.significato}"
        riga = taglia(f"  {'▶ ' if i == sel else '  '}{testo}", larg)
        righe.append(f"\033[7m{riga}\033[0m" if i == sel else riga)

    while len(righe) < visibili + 2:
        righe.append("")

    n_ris = sum(1 for e in elementi if e is not None)
    if not elementi:
        stato = "(glossario vuoto: digita un nome per aggiungerlo)"
    elif n_ris == 0:
        stato = "nessun risultato"
    else:
        stato = f"{n_ris} su {totale}" if query.strip() else f"{totale} voci"
        if elementi[-1] is None:
            stato += f"  ·  ↑ dalla prima riga: aggiungi '{normalizza_nome(query)}'"
    righe.append(taglia(f"  {stato}", larg))

    righe += [
        f"  {sep}",
        taglia("  [↑↓] scegli   [Invio] apri/aggiungi   [Esc] torna al menu", larg),
    ]
    return righe


def print_block(lines: list[str]) -> int:
    sys.stdout.write("\n".join(lines))
    sys.stdout.flush()
    return len(lines)


def clear_block(n: int) -> None:
    sys.stdout.write(f"\r\033[{n - 1}A\033[J")
    sys.stdout.flush()


def scegli_voce(g: Glossario) -> Optional[Scelta]:
    """Finder interattivo. Ritorna la scelta, oppure None se si preme Esc."""
    query, sel, top = "", 0, 0
    n = 0

    def disegna() -> tuple[int, list[str]]:
        visibili = max(3, min(MAX_RESULTS, shutil.get_terminal_size((80, 24)).lines - 9))
        return visibili, costruisci_blocco(query, elementi, sel, top, visibili, len(g))

    sys.stdout.write("\033[?25l")  # nasconde il cursore
    print()
    try:
        with modalita_tasti():
            elementi = _elementi(g, query)
            visibili, blocco = disegna()
            n = print_block(blocco)

            while True:
                tasto = leggi_tasto()

                if tasto == ESC:
                    return None

                if tasto == ENTER:
                    if not elementi:
                        continue
                    scelto = elementi[sel]
                    if scelto is None:
                        return Scelta("nuova", nome=normalizza_nome(query))
                    return Scelta("apri", voce=scelto)

                if tasto == BACKSPACE:
                    if not query:
                        continue
                    query, sel, top = query[:-1], 0, 0
                elif tasto == UP and elementi:
                    sel = (sel - 1) % len(elementi)
                elif tasto == DOWN and elementi:
                    sel = (sel + 1) % len(elementi)
                elif len(tasto) == 1 and tasto.isprintable():
                    query, sel, top = query + tasto, 0, 0
                else:
                    continue

                elementi = _elementi(g, query)
                visibili = max(3, min(MAX_RESULTS, shutil.get_terminal_size((80, 24)).lines - 9))
                if sel < top:
                    top = sel
                elif sel >= top + visibili:
                    top = sel - visibili + 1

                # Se ci sono altri tasti in coda (es. incolla) si ridisegna solo alla fine.
                if not tasto_pronto():
                    visibili, blocco = disegna()
                    clear_block(n)
                    n = print_block(blocco)
    finally:
        if n:
            clear_block(n)
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()


# ── Interazione con le voci ────────────────────────────────────────────────────

def stampa_descrizione(descrizione: str) -> None:
    if not descrizione.strip():
        print("  (nessuna descrizione)")
        return

    sep = "─" * min(45, larghezza_terminale() - 2)
    print("  Descrizione:")
    print(f"  {sep}")
    for riga in descrizione.splitlines():
        print(f"  {riga}")
    print(f"  {sep}")


def input_multiline(prompt: str = "") -> str:
    """Testo su più righe, anche con righe vuote. Si termina con DUE righe vuote."""
    print(prompt)
    print("  (termina con due righe vuote)\n")

    righe: list[str] = []
    vuote = 0
    while True:
        try:
            riga = input()
        except EOFError:
            break
        if riga.strip():
            vuote = 0
        else:
            vuote += 1
            if vuote == 2:
                break
        righe.append(riga)
    return "\n".join(righe).strip("\n").rstrip()


def applica(g: Glossario, sessione: Sessione, modifica: Modifica, messaggio: str) -> bool:
    """Salva il glossario e registra la modifica per il commit."""
    try:
        g.salva()
    except OSError as e:
        print(f"\n  ⚠ Salvataggio non riuscito: {e}")
        print("    La modifica è solo in memoria: riprova o controlla i permessi del file.")
        return False
    sessione.modifiche.append(modifica)
    print(f"\n  ✔ {messaggio}")
    return True


def crea_voce(g: Glossario, nome: str, sessione: Sessione) -> None:
    errore = valida_nome(nome)
    if errore:
        print(f"\n  ⚠ {errore}")
        return

    print(f"\n  '{nome}' non è nel glossario.\n")
    significato = input(f"  Significato di '{nome}' (Invio = annulla): ").strip()
    if not significato:
        print("\n  Annullato.")
        return

    descrizione = input_multiline("\n  Descrizione dettagliata (facoltativa):")
    g.aggiungi(Voce(nome, significato, descrizione))
    applica(g, sessione, Modifica("aggiunta", nome, significato), f"'{nome}' salvato.")


def _modifica_significato(g: Glossario, voce: Voce, sessione: Sessione) -> None:
    nuovo = input(f"\n  Nuovo significato per '{voce.nome}' (Invio = invariato): ").strip()
    if nuovo and nuovo != voce.significato:
        voce.significato = nuovo
        applica(g, sessione, Modifica("modifica", voce.nome, "significato aggiornato"),
                "Significato aggiornato.")


def _modifica_descrizione(g: Glossario, voce: Voce, sessione: Sessione) -> None:
    print("\n  Descrizione attuale:\n")
    stampa_descrizione(voce.descrizione)
    modo = input("\n  [S] Sostituisci   [A] Aggiungi in coda   [Invio] Annulla\n  > ").strip().upper()

    if modo == "S":
        nuova = input_multiline("\n  Nuova descrizione:")
        if not nuova and voce.descrizione:
            if input("\n  Descrizione vuota: rimuoverla? [s/N] ").strip().lower() != "s":
                return
    elif modo == "A":
        extra = input_multiline("\n  Testo da aggiungere:")
        if not extra:
            return
        nuova = f"{voce.descrizione}\n\n{extra}" if voce.descrizione else extra
    else:
        return

    if nuova != voce.descrizione:
        voce.descrizione = nuova
        applica(g, sessione, Modifica("modifica", voce.nome, "descrizione aggiornata"),
                "Descrizione aggiornata.")


def _rinomina(g: Glossario, voce: Voce, sessione: Sessione) -> None:
    testo = input(f"\n  Nuovo nome per '{voce.nome}' (Invio = annulla): ").strip()
    if not testo:
        return
    nuovo = normalizza_nome(testo)
    errore = valida_nome(nuovo)
    if errore:
        print(f"\n  ⚠ {errore}")
        return
    if nuovo == voce.nome:
        return
    if nuovo in g and chiave(nuovo) != chiave(voce.nome):
        print(f"\n  ⚠ '{nuovo}' esiste già nel glossario.")
        return

    vecchio = voce.nome
    g.rinomina(vecchio, nuovo)
    applica(g, sessione, Modifica("rinomina", vecchio, nuovo), f"'{vecchio}' rinominato in '{nuovo}'.")


def _elimina(g: Glossario, voce: Voce, sessione: Sessione) -> None:
    if input(f"\n  Eliminare '{voce.nome}'? [s/N] ").strip().lower() == "s":
        nome = voce.nome
        g.elimina(nome)
        applica(g, sessione, Modifica("eliminazione", nome), f"'{nome}' eliminato.")


def gestisci_voce(g: Glossario, voce: Voce, sessione: Sessione) -> None:
    print(f"\n  ✔ {voce.nome}")
    print(f"  Significato: {voce.significato}\n")
    stampa_descrizione(voce.descrizione)

    print("\n  [M] Modifica significato")
    print("  [D] Modifica descrizione")
    print("  [R] Rinomina")
    print("  [E] Elimina")
    print("  [Invio] Niente")

    azioni = {
        "M": _modifica_significato,
        "D": _modifica_descrizione,
        "R": _rinomina,
        "E": _elimina,
    }
    azione = azioni.get(input("\n  > ").strip().upper())
    if azione:
        azione(g, voce, sessione)


def cerca_e_modifica(g: Glossario, sessione: Sessione) -> None:
    while True:
        scelta = scegli_voce(g)
        if scelta is None:
            break
        if scelta.tipo == "apri":
            gestisci_voce(g, scelta.voce, sessione)
        else:
            crea_voce(g, scelta.nome, sessione)
    sessione.sincronizza()


# ── Menu ───────────────────────────────────────────────────────────────────────

def mostra_tutti(g: Glossario) -> None:
    if not len(g):
        print("\n  Il glossario è vuoto.")
        return

    larg = larghezza_terminale()
    sep = "─" * min(60, larg - 2)
    print(f"\n  {sep}")
    print(f"  {'ACRONIMO':<12} SIGNIFICATO")
    print(f"  {sep}")
    for voce in g.ordinate():
        print(taglia(f"  {voce.nome:<12} {voce.significato}", larg))
    print(f"  {sep}")
    print(f"  {len(g)} acronimo/i.\n")


def menu() -> None:
    print("\n╔════════════════════════════════╗")
    print("║      GLOSSARIO ACRONIMI        ║")
    print("╠════════════════════════════════╣")
    print("║  [1] Cerca / Inserisci         ║")
    print("║  [2] Mostra tutti              ║")
    print("║  [0] Esci                      ║")
    print("╚════════════════════════════════╝")


def ciclo_menu(g: Glossario, sessione: Sessione) -> None:
    while True:
        menu()
        scelta = input("  Scelta: ").strip()

        if scelta == "1":
            cerca_e_modifica(g, sessione)
        elif scelta == "2":
            mostra_tutti(g)
        elif scelta == "0":
            print("\n  Arrivederci! 👋\n")
            return
        else:
            print("  ⚠ Scelta non valida.")


# ── Main ───────────────────────────────────────────────────────────────────────

def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Glossario acronimi in Markdown, con push Git.")
    parser.add_argument("--file", type=Path, default=GLOSSARIO_FILE,
                        help=f"file del glossario (default: {GLOSSARIO_FILE.name} accanto allo script)")
    parser.add_argument("--no-git", action="store_true", help="non fare commit/push")
    args = parser.parse_args(argv)

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("Questo programma richiede un terminale interattivo.")

    abilita_ansi()

    percorso = args.file.expanduser().resolve()
    g = Glossario(percorso)
    try:
        avvisi = g.carica()
    except (OSError, UnicodeDecodeError) as e:
        sys.exit(f"Impossibile leggere {percorso}: {e}")
    for avviso in avvisi:
        print(f"  ⚠ {avviso}")

    sessione = Sessione(percorso, usa_git=not args.no_git)
    try:
        ciclo_menu(g, sessione)
    except (KeyboardInterrupt, EOFError):
        print("\n\n  Interrotto.")
    finally:
        sessione.sincronizza()  # le modifiche già salvate su file non restano senza commit


if __name__ == "__main__":
    main()

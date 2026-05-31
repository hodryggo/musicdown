#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
baixar_suamusica.py
-------------------
Baixa os primeiros N CDs da listagem "Mais ouvidas" do Sua Música,
extrai o .zip para /media/musicas/<NOME DO CD>/ e apaga o .zip.

Como funciona:
- Abre a pagina de listagem (Next.js, renderizada por JS) com um navegador real.
- Pega os links dos primeiros N CDs no topo da lista.
- Para cada CD: abre a pagina, clica em "Baixar CD", captura o download
  (mesmo que abra aba de anuncio no meio), extrai e limpa.

Rode primeiro com HEADLESS = False pra VER o navegador trabalhando e
confirmar que os cliques/seletores batem com o site. Depois mude pra True.
"""

import asyncio
import os
import re
import sys
import shutil
import zipfile
import unicodedata
import tempfile
from pathlib import Path

from playwright.async_api import async_playwright, TimeoutError as PWTimeout

# ----------------------------- CONFIG --------------------------------------
LIST_URL     = "https://suamusica.com.br/top/cds/ouvidas/mes/todos"
OUTPUT_DIR   = Path("/media/musicas")
NUM_CDS      = 4                 # quantos CDs do topo baixar (pode passar por argv)
HEADLESS     = False             # True = sem janela; False = mostra o navegador
DL_TIMEOUT   = 240               # segundos de espera por cada download
CLICK_TRIES  = 3                 # tentativas de clicar em "Baixar CD"
SKIP_EXISTING = True             # True = pula CD que ja tem pasta em OUTPUT_DIR
FUZZY_MATCH   = True             # True = compara por palavras (tolera acento/pontuacao);
                                 # False = so pula se o nome bater exatamente
# ---------------------------------------------------------------------------

# Segmentos de URL que NAO sao paginas de CD (pra filtrar a lista de links)
BLOCKLIST = {
    "top", "sobre", "playlists", "playlist", "artista", "artistas", "perfil",
    "noticias", "noticia", "radio", "generos", "genero", "busca", "search",
    "anuncie", "login", "cadastro", "upload", "app", "assets", "img",
}


def slugify_fallback(url: str) -> str:
    """Ultimo recurso: nome do CD a partir do slug da URL."""
    slug = url.rstrip("/").split("/")[-1]
    return slug.replace("-", " ").strip().title() or "cd_sem_nome"


def sanitize(name: str) -> str:
    """Deixa o nome seguro pra virar nome de pasta no Linux."""
    name = name.strip()
    # remove caracteres problematicos, mantem acentos
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name[:180] or "cd_sem_nome"


def normalize(name: str) -> str:
    """Normaliza pra comparar: sem acento, minusculo, so letras/numeros e espaco."""
    name = unicodedata.normalize("NFKD", name)
    name = "".join(c for c in name if not unicodedata.combining(c))
    name = name.lower()
    name = re.sub(r"[^a-z0-9]+", " ", name)
    return re.sub(r"\s+", " ", name).strip()


def list_existing():
    """Lista as pastas (nao vazias) que ja existem em OUTPUT_DIR."""
    existing = []
    if OUTPUT_DIR.exists():
        for d in OUTPUT_DIR.iterdir():
            try:
                if d.is_dir() and any(d.iterdir()):
                    nn = normalize(d.name)
                    existing.append((d.name, nn, set(nn.split())))
            except Exception:
                pass
    return existing


def find_existing(title, existing):
    """Devolve o nome da pasta ja existente que corresponde ao CD, ou None."""
    nt = normalize(title)
    if not nt:
        return None
    tt = set(nt.split())
    for name, nn, tk in existing:
        if not nn:
            continue
        if nt == nn:                      # bateu exatamente (ja sem acento/pontuacao)
            return name
        if not FUZZY_MATCH:
            continue
        # um conjunto de palavras contido no outro...
        if tt <= tk:
            extra = tk - tt
        elif tk <= tt:
            extra = tt - tk
        else:
            continue
        # ...desde que a diferenca NAO seja um numero (ex: "vol 9" != "vol 10")
        if extra and not any(e.isdigit() for e in extra):
            return name
    return None


async def dismiss_banners(page):
    """Tenta fechar banner de cookies/consentimento, se aparecer."""
    candidates = [
        "button:has-text('Aceitar')",
        "button:has-text('Aceito')",
        "button:has-text('Concordo')",
        "button:has-text('OK')",
        "button:has-text('Fechar')",
        "[aria-label='Fechar']",
    ]
    for sel in candidates:
        try:
            el = page.locator(sel).first
            if await el.is_visible(timeout=1500):
                await el.click(timeout=1500)
                await page.wait_for_timeout(400)
        except Exception:
            pass


async def collect_album_urls(page, n):
    """Pega os primeiros N links de CD do topo da listagem."""
    await page.goto(LIST_URL, wait_until="domcontentloaded")
    await dismiss_banners(page)
    # espera os cards carregarem (a lista vem por JS)
    try:
        await page.wait_for_selector("a[href]", timeout=20000)
        await page.wait_for_timeout(2500)
    except PWTimeout:
        pass

    hrefs = await page.eval_on_selector_all(
        "a[href]", "els => els.map(e => e.getAttribute('href'))"
    )

    seen, urls = set(), []
    for h in hrefs:
        if not h:
            continue
        # normaliza pra path absoluto
        path = h.replace("https://suamusica.com.br", "").replace("http://suamusica.com.br", "")
        if not path.startswith("/"):
            continue
        parts = [p for p in path.split("?")[0].split("#")[0].split("/") if p]
        # pagina de CD = exatamente 2 segmentos: /artista/slug-do-cd
        if len(parts) != 2:
            continue
        if parts[0].lower() in BLOCKLIST:
            continue
        full = "https://suamusica.com.br/" + "/".join(parts)
        if full in seen:
            continue
        seen.add(full)
        urls.append(full)
        if len(urls) >= n:
            break
    return urls


async def get_title(page, url):
    """Nome do CD: tenta o <h1>, depois o <title>, senao usa o slug."""
    for sel in ["h1", "h2"]:
        try:
            t = (await page.locator(sel).first.inner_text(timeout=2500)).strip()
            if t:
                return sanitize(t)
        except Exception:
            pass
    try:
        t = await page.title()
        t = re.split(r"\s*[-|]\s*", t)[0].strip()
        if t:
            return sanitize(t)
    except Exception:
        pass
    return sanitize(slugify_fallback(url))


async def download_one(context, url, existing):
    """Abre o CD, clica em Baixar CD e devolve o caminho do .zip baixado."""
    page = await context.new_page()

    # qualquer aba nova (anuncio) que NAO seja o download a gente fecha depois
    captured = {"download": None}

    async def on_download(download):
        if captured["download"] is None:
            captured["download"] = download

    def attach(p):
        p.on("download", lambda d: asyncio.create_task(on_download(d)))

    attach(page)
    context.on("page", attach)

    await page.goto(url, wait_until="domcontentloaded")
    await dismiss_banners(page)
    title = await get_title(page, url)
    print(f"  -> CD: {title}")

    # ja existe na pasta? entao nem clica em baixar
    if SKIP_EXISTING:
        match = find_existing(title, existing)
        if match:
            print(f"     JA EXISTE (pasta: '{match}') -> pulando")
            await page.close()
            return ("__SKIP__", None)

    button_selectors = [
        "button:has-text('Baixar CD')",
        "a:has-text('Baixar CD')",
        "text=Baixar CD",
    ]

    deadline = asyncio.get_event_loop().time() + DL_TIMEOUT
    tries = 0
    while captured["download"] is None and asyncio.get_event_loop().time() < deadline:
        if tries < CLICK_TRIES:
            for sel in button_selectors:
                try:
                    btn = page.locator(sel).first
                    if await btn.is_visible(timeout=2000):
                        await page.bring_to_front()
                        await btn.click(timeout=3000)
                        tries += 1
                        break
                except Exception:
                    continue
        # fecha abas de anuncio (qualquer pagina que nao seja a principal)
        for p in list(context.pages):
            if p is not page and not p.is_closed():
                try:
                    await p.close()
                except Exception:
                    pass
        await page.wait_for_timeout(1500)

    if captured["download"] is None:
        await page.close()
        raise RuntimeError(f"Nao consegui iniciar o download de: {title}")

    download = captured["download"]
    tmp_zip = Path(tempfile.gettempdir()) / f"{sanitize(title)}.zip"
    await download.save_as(str(tmp_zip))
    await page.close()
    return title, tmp_zip


def extract_and_cleanup(title, zip_path: Path):
    """Extrai o zip pra OUTPUT_DIR/<title> e apaga o zip."""
    dest = OUTPUT_DIR / title
    dest.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(dest)
        print(f"     extraido em: {dest}")
    finally:
        try:
            zip_path.unlink()
            print(f"     zip apagado: {zip_path.name}")
        except FileNotFoundError:
            pass


async def main():
    n = NUM_CDS
    if len(sys.argv) > 1 and sys.argv[1].isdigit():
        n = int(sys.argv[1])

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=HEADLESS)
        context = await browser.new_context(accept_downloads=True)

        page = await context.new_page()
        print(f"Lendo a lista: {LIST_URL}")
        urls = await collect_album_urls(page, n)
        await page.close()

        if not urls:
            print("Nenhum CD encontrado. Rode com HEADLESS=False pra inspecionar.")
            await browser.close()
            return

        print(f"{len(urls)} CD(s) encontrados:")
        for i, u in enumerate(urls, 1):
            print(f"  {i}. {u}")

        existing = list_existing()
        if SKIP_EXISTING:
            print(f"{len(existing)} pasta(s) ja existentes em {OUTPUT_DIR} (serao puladas).")

        baixados = pulados = falhas = 0
        for i, u in enumerate(urls, 1):
            print(f"\n[{i}/{len(urls)}] {u}")
            try:
                title, zip_path = await download_one(context, u, existing)
                if title == "__SKIP__":
                    pulados += 1
                    continue
                extract_and_cleanup(title, zip_path)
                # registra o que acabou de baixar pra nao repetir na mesma rodada
                nn = normalize(title)
                existing.append((title, nn, set(nn.split())))
                baixados += 1
            except Exception as e:
                falhas += 1
                print(f"     ERRO: {e}")

        await browser.close()
    print(f"\nConcluido. Baixados: {baixados} | Pulados: {pulados} | Falhas: {falhas}")


if __name__ == "__main__":
    asyncio.run(main())

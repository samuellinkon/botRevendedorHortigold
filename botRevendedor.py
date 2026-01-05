# cds_to_woo_prices_via_uploader.py
# -------------------------------------------------------
# Fluxo por página (sempre 2 abas):
#   1) Novo contexto (cookies limpos)
#   2) Aba CDS: login -> listar ESCOLA -> forçar 100/pg -> ir à página N
#               -> raspar (SKU + Prç Compra) -> CSV
#   3) Aba WP:  login -> importador Woo -> upload CSV -> "Atualizar existentes"
#               -> Executar
#   4) Fecha as DUAS abas (fecha o contexto) e vai para a próxima página
#
# Logging (atualiza DURANTE a execução):
#   - logs/AAAA-MM-DD/run.log            (append por ciclo)
#   - logs/AAAA-MM-DD/updated_skus.csv   (append por ciclo)
#
# Requisitos:
#   pip install playwright==1.47.0
#   playwright install chromium
#
# Execução:
#   python3 cds_to_woo_prices_via_uploader.py
# -------------------------------------------------------

from pathlib import Path
from typing import Optional, List, Tuple
from playwright.sync_api import sync_playwright
import re, math, random, string, logging, shutil
from datetime import datetime
try:
    from zoneinfo import ZoneInfo   # Python 3.9+
except Exception:
    ZoneInfo = None

# ========= CONFIG =========
HEADLESS        = False   # True = mais rá (sem UI)
SLOWMO          = 0     # ms entre ações
TIMEOUT_MS      = 180000  # 180s: tempo padrão de ações
NAV_RETRIES     = 4       # tentativas de navegação (goto)
MAX_CYCLE_RETRIES = 2     # retries do ciclo inteiro (CDS+WP)

OUTPUT_DIR   = Path("downloads")
FINAL_PREFIX = "product-sku_preco_for_woocommerce"  # prefixo do CSV por página
COPY_PAGE_CSV_TO_LOGS = False   # coloque True se quiser copiar cada CSV de página para a pasta de logs do dia

# --- CDS ---
CDS_URL   = "http://63.143.45.98:800/"
CDS_USER  = "hortigold"
CDS_PASS  = "hortigold@4120"
CLIENT_USER = "marcela"
CLIENT_PASS = "1"
CLIENT_MODALIDADE_VALUE = "2"  # 2 = Retaguarda
REL_LISTA = (CDS_URL.rstrip("/") + "/relatorio-dos-produtos")

# (Opcional) forçar nomes exatos de colunas
PRICE_SKU_COL   = ""  # p.ex. "Código Base"
PRICE_VALUE_COL = "PADRAO"  # Forçar uso da coluna PADRAO (preço padrão/venda)

# Logs por item (mostra cada SKU/Preço no log)
LOG_EVERY_ROW = True

# --- WordPress (Woo) ---
WP_URL  = "https://hortigold.com.br/revendedor/"
WP_USER = "admin"
WP_PASS = "figueiredo"

# ========================= LOGGING =========================
BASE_DIR = Path(__file__).resolve().parent
LOGS_ROOT = BASE_DIR / "logs"

def _now_recife():
    if ZoneInfo:
        return datetime.now(ZoneInfo("America/Recife"))
    return datetime.now()

RUN_NOW = _now_recife()
RUN_DATE_DIR = LOGS_ROOT / RUN_NOW.strftime("%Y-%m-%d")     # PASTA DO DIA (fixa por data)
RUN_ID = RUN_NOW.strftime("%H%M%S")                         # ID desta execução (hhmmss)
RUN_LOG_PATH = RUN_DATE_DIR / "run.log"                     # arquivo diário (append)
RUN_SKUS_PATH = RUN_DATE_DIR / "updated_skus.csv"           # arquivo diário (append)

logger = logging.getLogger("cds2woo")
logger.setLevel(logging.INFO)
logger.propagate = False  # evitar duplicar em root

def setup_logging():
    RUN_DATE_DIR.mkdir(parents=True, exist_ok=True)
    # limpar handlers antigos
    for h in list(logger.handlers):
        logger.removeHandler(h)
    # arquivo (append)
    fh = logging.FileHandler(RUN_LOG_PATH, encoding="utf-8", mode="a")
    fh.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    # console
    ch = logging.StreamHandler()
    ch.setLevel(logging.INFO)
    ch.setFormatter(fmt)
    logger.addHandler(ch)
    # header do CSV (se ainda não existir)
    if not RUN_SKUS_PATH.exists():
        with RUN_SKUS_PATH.open("w", encoding="utf-8", newline="") as f:
            f.write("run_id,date,page,sku,price,source_csv\n")

def flush_logs():
    for h in logger.handlers:
        try:
            h.flush()
        except Exception:
            pass

def mask(s: str) -> str:
    if not s:
        return ""
    return (s[:1] + "***") if len(s) > 1 else "*"

def log_run_header():
    logger.info("===== NOVA EXECUÇÃO =====")
    logger.info(f"Logs em: {RUN_DATE_DIR}")
    logger.info(f"CDS_URL={CDS_URL} | CDS_USER={CDS_USER} | CLIENT_USER={CLIENT_USER} | MOD={CLIENT_MODALIDADE_VALUE}")
    logger.info(f"WP_URL={WP_URL} | WP_USER={WP_USER} | WP_PASS={mask(WP_PASS)}")
    logger.info(f"HEADLESS={HEADLESS} | SLOWMO={SLOWMO} | TIMEOUT_MS={TIMEOUT_MS} | NAV_RETRIES={NAV_RETRIES} | MAX_CYCLE_RETRIES={MAX_CYCLE_RETRIES}")

def append_skus_to_run_csv(pairs: List[Tuple[str,str]], page_idx: int, source_csv: Path):
    date_str = RUN_NOW.strftime("%Y-%m-%d")
    with RUN_SKUS_PATH.open("a", encoding="utf-8", newline="") as f:
        for sku, price in pairs:
            f.write(f"{RUN_ID},{date_str},{page_idx+1},{sku},{price},{source_csv.name}\n")

# ========================= Helpers =========================
def norm(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"\s+", " ", s)
    rep = {"ç":"c","á":"a","à":"a","â":"a","ã":"a","é":"e","ê":"e","í":"i",
           "ó":"o","ô":"o","õ":"o","ú":"u","ü":"u","–":"-","—":"-"}
    for k,v in rep.items():
        s = s.replace(k, v)
    return s

def clean_price_to_float(v) -> Optional[float]:
    if v is None: return None
    s = str(v).strip()
    if not s: return None
    t = re.sub(r"[^0-9,\.]", "", s)
    if not t: return None
    if "," in t and "." in t:
        last_comma, last_dot = t.rfind(","), t.rfind(".")
        t = t.replace(".", "").replace(",", ".") if last_comma > last_dot else t.replace(",", "")
    elif "," in t:
        t = t.replace(".", "").replace(",", ".")
    else:
        t = t.replace(",", "")
    try:
        return float(t)
    except Exception:
        return None

# ---------- Utilidades Playwright ----------
def close_overlays(page):
    try: page.keyboard.press("Escape")
    except: pass
    try:
        page.evaluate("""
            for (const sel of [
              '#info-modal','.modal-backdrop','.loading','.carregandoVendas',
              '.swal2-container','.swal2-shown','.toast','.iziToast',
              '.modal.show','.modal.in'
            ]) {
              document.querySelectorAll(sel).forEach(e=>{ try { e.remove(); } catch(_){} });
            }
        """)
    except Exception:
        pass

def _route_block_heavy(route, request):
    rt = request.resource_type
    if rt in ("image", "media", "font"):
        return route.abort()
    return route.continue_()

def _wait_processing(page, show_timeout=2000, hide_timeout=15000):
    try:
        page.wait_for_selector("#table-relatorio-lista-prod_processing", state="visible", timeout=show_timeout)
    except Exception:
        pass
    try:
        page.wait_for_selector("#table-relatorio-lista-prod_processing", state="hidden", timeout=hide_timeout)
    except Exception:
        pass
    page.wait_for_timeout(150)

def _wait_table_rows(page, timeout_ms: int = 15000):
    try:
        page.wait_for_selector("#table-relatorio-lista-prod tbody tr", timeout=timeout_ms)
        return
    except Exception:
        pass
    try:
        page.reload(wait_until="domcontentloaded", timeout=60000)
    except Exception:
        pass
    _wait_processing(page)
    page.wait_for_selector("#table-relatorio-lista-prod tbody tr", timeout=timeout_ms)

def robust_goto(page, url: str, tries: int = NAV_RETRIES):
    last_err = None
    for i in range(1, tries + 1):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=TIMEOUT_MS)
            return
        except Exception as e:
            last_err = e
        for wait in ("load", "networkidle"):
            try:
                page.goto(url, wait_until=wait, timeout=TIMEOUT_MS)
                return
            except Exception as e2:
                last_err = e2
        try:
            page.goto(CDS_URL, wait_until="domcontentloaded", timeout=60000)
        except Exception:
            pass
        try:
            page.evaluate("(u)=>{ window.location.href = u; }", url)
            page.wait_for_url(re.compile(r"relatorio-dos-produtos"), timeout=60000)
            return
        except Exception:
            pass
        page.wait_for_timeout(1000 * i)
    raise last_err

def _is_len_100(page) -> bool:
    try:
        cur = page.eval_on_selector(
            "select[name='table-relatorio-lista-prod_length']",
            "el => el ? el.value : null"
        )
        if cur != "100":
            return False
        ok = page.evaluate("""
            () => {
              const info = document.querySelector('#table-relatorio-lista-prod_info');
              if (!info) return false;
              const t = (info.textContent || '').toLowerCase();
              return t.includes('1 a 100') || t.includes('1 to 100') || (t.includes('de') && t.includes('100'));
            }
        """)
        return bool(ok)
    except Exception:
        return False

def set_length_100(page):
    close_overlays(page)
    page.wait_for_selector("#table-relatorio-lista-prod", timeout=30000)
    if _is_len_100(page):
        return
    page.evaluate("""
    () => {
      try {
        const $ = window.jQuery || window.$;
        if ($ && $.fn && $.fn.dataTable) {
          const api = $('#table-relatorio-lista-prod').DataTable();
          if (api) { api.page.len(100).draw(false); return 'dtapi'; }
        }
      } catch (e) {}
      return 'no-dt';
    }
    """)
    _wait_processing(page)
    if _is_len_100(page):
        logger.info("[CDS] Length=100 via DataTables API.")
        return
    page.evaluate("""
    () => {
      const sel = document.querySelector("select[name='table-relatorio-lista-prod_length']");
      if (!sel) return 'no-select';
      sel.value = '100';
      try {
        const $ = window.jQuery || window.$;
        if ($) { $(sel).val('100').trigger('change'); return 'jquery-change'; }
      } catch (e) {}
      sel.dispatchEvent(new Event('change', {bubbles:true}));
      return 'native-change';
    }
    """)
    _wait_processing(page)
    if _is_len_100(page):
        logger.info("[CDS] Length=100 via <select> (change).")
        return
    try:
        sel = page.locator("select[name='table-relatorio-lista-prod_length']").first
        if sel.count():
            sel.scroll_into_view_if_needed()
            sel.select_option("100")
            page.evaluate("el => { el.dispatchEvent(new Event('input', {bubbles:true})); el.dispatchEvent(new Event('change', {bubbles:true})); }", sel)
    except Exception:
        pass
    _wait_processing(page)
    if _is_len_100(page):
        logger.info("[CDS] Length=100 via select_option.")
        return
    page.evaluate("""
    () => {
      try {
        const $ = window.jQuery || window.$;
        if ($ && $.fn && $.fn.dataTable) {
          const api = $('#table-relatorio-lista-prod').DataTable();
          if (api) { api.page.len(100).draw(false); return 'dtapi-2'; }
        }
      } catch (e) {}
      return 'fail';
    }
    """)
    _wait_processing(page)
    if not _is_len_100(page):
        logger.info("[CDS] AVISO: não consegui fixar 100 por página; seguindo com o valor atual.")

def goto_cds_list(page):
    logger.info("[CDS] Abrindo relatório (ESCOLA)...")
    robust_goto(page, REL_LISTA)
    close_overlays(page)
    try:
        page.select_option("#tabela", "3")
    except Exception:
        try:
            page.select_option("#tabela", label=re.compile(r"ESCOLA", re.I))
        except Exception:
            pass
    if page.locator("#btn-consultar-lista-produtos").count():
        try:
            with page.expect_navigation(wait_until="domcontentloaded", timeout=60000):
                page.click("#btn-consultar-lista-produtos")
        except Exception:
            try:
                page.evaluate("document.querySelector('#btn-consultar-lista-produtos')?.click()")
            except Exception:
                pass
    _wait_processing(page)
    page.wait_for_selector("#table-relatorio-lista-prod", state="visible", timeout=30000)
    set_length_100(page)
    _wait_table_rows(page, timeout_ms=20000)

def datatables_info(page) -> dict:
    try:
        info = page.evaluate("""
        () => {
          try{
            const $ = window.jQuery || window.$;
            if ($ && $.fn && $.fn.dataTable) {
              const t = $('#table-relatorio-lista-prod').DataTable();
              if (t) return t.page.info();
            }
          }catch(e){}
          return null;
        }
        """)
        if info: return info
    except Exception:
        pass
    try:
        txt = page.inner_text("#table-relatorio-lista-prod_info").strip()
        m = re.search(r"de\s+([\d\.\,]+)\s+resultados", txt, flags=re.I)
        total = None
        if m:
            total_s = m.group(1).replace(".", "").replace(",", "")
            total = int(total_s)
        per = page.eval_on_selector(
            "select[name='table-relatorio-lista-prod_length']",
            "el => el ? parseInt(el.value, 10) : null"
        )
        if not per:
            per = len(page.query_selector_all("#table-relatorio-lista-prod tbody tr"))
        if not total:
            total = per
        pages = math.ceil(total / max(per, 1))
        return {"recordsTotal": total, "length": per, "pages": pages}
    except Exception:
        return {"recordsTotal": 0, "length": 10, "pages": 1}

def go_to_page_index(page, index: int):
    if index <= 0:
        return
    page.evaluate("""
    (i) => {
      try {
        const $ = window.jQuery || window.$;
        if ($ && $.fn && $.fn.dataTable) {
          const tbl = $('#table-relatorio-lista-prod').DataTable();
          if (tbl) { tbl.page(i).draw(false); return 'dtapi'; }
        }
      } catch(e) {}
      return 'no-dt';
    }
    """, index)
    _wait_processing(page)
    try:
        active = page.locator("#table-relatorio-lista-prod_paginate li.active").first
        cur_txt = (active.inner_text().strip() if active.count() else "")
        if cur_txt == str(index + 1):
            return
    except Exception:
        pass
    try:
        a = page.locator(f"#table-relatorio-lista-prod_paginate a", has_text=str(index + 1)).first
        if a.count():
            a.click()
            _wait_processing(page)
            return
    except Exception:
        pass
    for _ in range(index):
        next_btn = page.locator("#table-relatorio-lista-prod_next:not(.disabled)").first
        if next_btn.count() == 0:
            break
        next_btn.click()
        _wait_processing(page)

def has_next_page(page) -> bool:
    try:
        li = page.locator("#table-relatorio-lista-prod_next").first
        if li.count() == 0:
            return False
        klass = li.get_attribute("class") or ""
        return "disabled" not in klass
    except Exception:
        return False

# ====================== CDS scraping ======================
def login_cds(page):
    logger.info("[CDS] Login...")
    robust_goto(page, CDS_URL)
    page.fill("#cdslogin", CDS_USER)
    page.fill("#cdssenha", CDS_PASS)
    try:
        with page.expect_navigation(wait_until="domcontentloaded", timeout=TIMEOUT_MS):
            page.click("#btn-login")
    except Exception:
        pass
    try:
        page.wait_for_selector("#usuariologin", state="visible", timeout=45000)
    except Exception:
        close_overlays(page)
        page.wait_for_selector("#usuariologin", timeout=30000)
    page.fill("#usuariologin", CLIENT_USER)
    page.fill("#usuariosenha", CLIENT_PASS)
    try: page.select_option("#modalidade", CLIENT_MODALIDADE_VALUE)
    except Exception: pass
    try:
        with page.expect_navigation(wait_until="networkidle", timeout=TIMEOUT_MS):
            page.click("#_btn-login")
    except Exception:
        page.wait_for_load_state("networkidle", timeout=45000)

def detect_indices(page) -> Tuple[int,int]:
    headers = page.eval_on_selector_all(
        "#table-relatorio-lista-prod thead th",
        "ths => ths.map(th => (th.innerText || th.textContent || '').trim())"
    )
    if not headers:
        raise RuntimeError("Cabeçalhos não encontrados.")
    nheaders = [norm(h) for h in headers]

    def match_forced(val: str) -> Optional[int]:
        if not val: return None
        v = norm(val)
        for i, nh in enumerate(nheaders):
            if nh == v: return i
        for i, nh in enumerate(nheaders):
            if v in nh: return i
        return None

    sku_idx = match_forced(PRICE_SKU_COL)
    if sku_idx is None:
        for i, nh in enumerate(nheaders):
            if any(c in nh for c in ["codigo base","código base","cod base","sku","referencia","referência","codigo"]):
                sku_idx = i; break

    price_idx = match_forced(PRICE_VALUE_COL)
    if price_idx is None:
        # Primeiro, procurar por coluna PADRAO (preço padrão/venda)
        padrao_candidates = [
            "padrao", "padrão", "preco padrao", "preço padrão", 
            "preco de venda", "preço de venda", "preco venda", "preço venda",
            "escola", "preco", "preço", "valor", "venda"
        ]
        for i, nh in enumerate(nheaders):
            if any(c in nh for c in padrao_candidates):
                price_idx = i; break
    if price_idx is None:
        # Se não encontrar PADRAO, usar preço de compra como fallback
        purchase_candidates = [
            "prc compra", "prç compra", "preco compra", "preço compra",
            "preco de compra", "preço de compra", "preco custo",
            "preço custo", "preco de custo", "preço de custo", "custo", "compra"
        ]
        for i, nh in enumerate(nheaders):
            if any(c in nh for c in purchase_candidates):
                price_idx = i; break

    if sku_idx is None or price_idx is None:
        raise RuntimeError(f"Não achei colunas SKU/Preço. Cabeçalhos: {headers} / norm={nheaders}")
    return sku_idx, price_idx

def scrape_current_page_pairs(page, sku_idx: int, price_idx: int) -> List[Tuple[str,str]]:
    _wait_table_rows(page, timeout_ms=20000)
    close_overlays(page)
    rows = page.eval_on_selector_all(
        "#table-relatorio-lista-prod tbody tr",
        "trs => trs.map(tr => Array.from(tr.querySelectorAll('td')).map(td => (td.innerText||td.textContent||'').trim()))"
    )
    pairs: List[Tuple[str,str]] = []
    for r in rows:
        if not r or max(sku_idx, price_idx) >= len(r): continue
        sku = (r[sku_idx] or "").strip()
        preco = clean_price_to_float(r[price_idx])
        if sku and preco is not None:
            if LOG_EVERY_ROW:
                logger.info(f"[CDS] SKU={sku} | PRECO_COMPRA={preco:.2f}")
            pairs.append((sku, f"{preco:.2f}"))
    return pairs

def save_csv_for_pairs(pairs: List[Tuple[str,str]], page_idx: int) -> Path:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    rand = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    path = OUTPUT_DIR / f"{FINAL_PREFIX}-p{page_idx+1}-{rand}.csv"
    with path.open("w", encoding="utf-8", newline="") as f:
        f.write("SKU,Regular price\n")
        for sku, price in pairs:
            f.write(f"{sku},{price}\n")
    logger.info(f"[CSV] {path} ({len(pairs)} linhas)")
    if COPY_PAGE_CSV_TO_LOGS:
        try:
            shutil.copy2(path, RUN_DATE_DIR / path.name)
            logger.info(f"[LOGS] CSV copiado para logs do dia: {RUN_DATE_DIR / path.name}")
        except Exception as e:
            logger.info(f"[LOGS] Falha ao copiar CSV para logs: {e}")
    return path

# ====================== WordPress (upload) ======================
def handle_admin_email_confirm(page):
    """Lida com o modal de confirmação de e-mail de administração do WordPress."""
    try:
        # Aguarda um pouco para o modal aparecer
        page.wait_for_timeout(2000)
        
        # Verifica se o formulário de confirmação de e-mail está presente
        form = page.locator("form.admin-email-confirm-form").first
        current_url = page.url
        logger.info(f"[WP] Verificando modal. URL: {current_url}")
        
        if form.count() == 0:
            # Tenta também verificar pela URL
            if "confirm_admin_email" in current_url:
                logger.info("[WP] URL indica modal de confirmação de e-mail (form não encontrado).")
            else:
                logger.info("[WP] Modal não encontrado e URL não indica modal.")
                return False
        else:
            logger.info("[WP] Formulário de confirmação de e-mail encontrado no DOM.")
        
        logger.info("[WP] Modal de confirmação de e-mail detectado. Confirmando...")
        
        # Tenta múltiplas estratégias para fechar o modal
        success = False
        
        # Estratégia 1: Clicar no botão "O e-mail está correto" via Playwright
        try:
            btn_confirm = page.locator("#correct-admin-email").first
            logger.info(f"[WP] Tentativa 1: Procurando #correct-admin-email. Encontrados: {btn_confirm.count()}")
            if btn_confirm.count() > 0:
                btn_confirm.scroll_into_view_if_needed()
                page.wait_for_timeout(500)
                logger.info("[WP] Clicando no botão #correct-admin-email...")
                with page.expect_navigation(wait_until="domcontentloaded", timeout=30000):
                    btn_confirm.click()
                logger.info("[WP] E-mail confirmado via botão (com navegação).")
                success = True
        except Exception as e:
            logger.info(f"[WP] Tentativa 1 falhou: {e}")
        
        if not success:
            try:
                btn_confirm = page.locator("input[name='correct-admin-email']").first
                logger.info(f"[WP] Tentativa 2: Procurando input[name='correct-admin-email']. Encontrados: {btn_confirm.count()}")
                if btn_confirm.count() > 0:
                    btn_confirm.scroll_into_view_if_needed()
                    page.wait_for_timeout(500)
                    logger.info("[WP] Clicando no input correct-admin-email...")
                    btn_confirm.click()
                    page.wait_for_timeout(2000)
                    page.wait_for_load_state("domcontentloaded", timeout=30000)
                    logger.info("[WP] E-mail confirmado via input (sem navegação).")
                    success = True
            except Exception as e:
                logger.info(f"[WP] Tentativa 2 falhou: {e}")
        
        # Estratégia 2: Clicar em "Lembre-me depois"
        if not success:
            try:
                link_later = page.locator("a[href*='remind_me_later']").first
                logger.info(f"[WP] Tentativa 3: Procurando link 'lembre-me depois'. Encontrados: {link_later.count()}")
                if link_later.count() > 0:
                    link_later.scroll_into_view_if_needed()
                    page.wait_for_timeout(500)
                    logger.info("[WP] Clicando em 'Lembre-me depois'...")
                    with page.expect_navigation(wait_until="domcontentloaded", timeout=30000):
                        link_later.click()
                    logger.info("[WP] Confirmação de e-mail adiada (lembre-me depois).")
                    success = True
            except Exception as e:
                logger.info(f"[WP] Tentativa 3 (lembre-me depois) falhou: {e}")
        
        # Estratégia 3: Submeter o formulário via JavaScript
        if not success:
            try:
                result = page.evaluate("""
                    () => {
                        const form = document.querySelector('form.admin-email-confirm-form');
                        if (!form) return {success: false, reason: 'form not found'};
                        
                        const btn = form.querySelector('#correct-admin-email, input[name="correct-admin-email"]');
                        if (btn) {
                            btn.click();
                            return {success: true, method: 'button click'};
                        }
                        
                        // Tenta submeter o formulário diretamente
                        try {
                            form.submit();
                            return {success: true, method: 'form submit'};
                        } catch (e) {
                            return {success: false, reason: 'submit failed: ' + e.message};
                        }
                    }
                """)
                if result.get("success"):
                    page.wait_for_timeout(2000)
                    page.wait_for_load_state("domcontentloaded", timeout=30000)
                    logger.info(f"[WP] Formulário submetido via JavaScript ({result.get('method')}).")
                    success = True
                else:
                    logger.info(f"[WP] JavaScript falhou: {result.get('reason')}")
            except Exception as e:
                logger.info(f"[WP] Tentativa 4 (JavaScript) falhou: {e}")
        
        # Verifica se o modal foi fechado
        if success:
            page.wait_for_timeout(2000)
            form_check = page.locator("form.admin-email-confirm-form").first
            if form_check.count() == 0:
                logger.info("[WP] Modal de confirmação de e-mail fechado com sucesso.")
                return True
            else:
                logger.info("[WP] AVISO: Modal ainda presente após tentativa de fechar.")
        
        return success
        
    except Exception as e:
        logger.info(f"[WP] Erro ao processar modal de confirmação de e-mail: {e}")
        return False

def wp_login(page):
    logger.info("[WP] Login...")
    page.goto(WP_URL.rstrip("/") + "/wp-login.php", wait_until="domcontentloaded", timeout=TIMEOUT_MS)
    page.fill("#user_login", WP_USER)
    page.fill("#user_pass", WP_PASS)
    with page.expect_navigation(wait_until="domcontentloaded", timeout=TIMEOUT_MS):
        page.click("#wp-submit")
    
    # Aguarda um pouco para a página carregar completamente
    page.wait_for_timeout(2000)
    
    # Verifica e trata o modal de confirmação de e-mail se aparecer
    modal_handled = handle_admin_email_confirm(page)
    if modal_handled:
        page.wait_for_timeout(3000)  # Aguarda mais tempo após fechar o modal
    
    # Verifica se ainda está no modal e tenta novamente
    max_retries = 3
    for retry in range(max_retries):
        form_check = page.locator("form.admin-email-confirm-form").first
        if form_check.count() > 0:
            logger.info(f"[WP] Modal ainda presente (tentativa {retry+1}/{max_retries}), tentando novamente...")
            handle_admin_email_confirm(page)
            page.wait_for_timeout(3000)
        else:
            break
    
    # Verifica se está logado de múltiplas formas
    logged_in = False
    
    # Verifica se ainda está no modal
    form_check = page.locator("form.admin-email-confirm-form").first
    current_url = page.url
    
    # Se ainda está no modal, tenta fechar mais uma vez
    if form_check.count() > 0 or "confirm_admin_email" in current_url:
        logger.info("[WP] Ainda no modal de confirmação. Tentando fechar novamente...")
        handle_admin_email_confirm(page)
        page.wait_for_timeout(5000)
        # Atualiza verificação
        form_check = page.locator("form.admin-email-confirm-form").first
        current_url = page.url
    
    # Tenta verificar login de múltiplas formas
    # 1. Verifica adminbar (método principal)
    try:
        page.wait_for_selector("#wpadminbar", timeout=15000)
        logger.info("[WP] Login confirmado - adminbar visível.")
        logged_in = True
    except Exception:
        logger.info("[WP] Adminbar não encontrado, tentando outras verificações...")
    
    # 2. Verifica se não está mais no modal e não está na página de login
    if not logged_in:
        if form_check.count() == 0 and "confirm_admin_email" not in current_url:
            if "wp-login.php" not in current_url:
                # Provavelmente está logado, mas adminbar não apareceu ainda
                logger.info("[WP] Não está no modal nem na página de login. Assumindo login bem-sucedido.")
                logged_in = True
            else:
                logger.info("[WP] Ainda na página de login. Login pode ter falhado.")
        else:
            logger.info("[WP] Ainda no modal de confirmação de e-mail.")
    
    # 3. Se não conseguiu confirmar login, tenta navegar para wp-admin
    if not logged_in:
        try:
            logger.info("[WP] Tentando navegar para wp-admin para verificar login...")
            page.goto(WP_URL.rstrip("/") + "/wp-admin/", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2000)
            
            # Verifica novamente o modal
            form_check = page.locator("form.admin-email-confirm-form").first
            if form_check.count() > 0:
                logger.info("[WP] Modal detectado após navegação. Fechando...")
                handle_admin_email_confirm(page)
                page.wait_for_timeout(3000)
            
            # Tenta encontrar adminbar novamente
            try:
                page.wait_for_selector("#wpadminbar", timeout=10000)
                logger.info("[WP] Login confirmado após navegação.")
                logged_in = True
            except Exception:
                # Verifica se está em alguma página do admin (mesmo sem adminbar)
                if "wp-admin" in page.url and "wp-login.php" not in page.url:
                    logger.info("[WP] Está na área admin (mesmo sem adminbar visível). Continuando...")
                    logged_in = True
        except Exception as e:
            logger.info(f"[WP] Erro ao verificar login via navegação: {e}")
    
    if not logged_in:
        logger.info("[WP] AVISO: Não foi possível confirmar login completamente, mas continuando mesmo assim...")
        logger.info(f"[WP] URL atual: {page.url}")
        logger.info("[WP] Se o script falhar, verifique manualmente se o login funcionou.")

def ensure_wp_logged(page):
    try:
        page.goto(WP_URL.rstrip("/") + "/wp-admin/", wait_until="domcontentloaded", timeout=TIMEOUT_MS)
        page.wait_for_timeout(2000)  # Pausa para modais aparecerem
        
        # Verifica se há modal de confirmação de e-mail
        form_check = page.locator("form.admin-email-confirm-form").first
        current_url = page.url
        if form_check.count() > 0 or "confirm_admin_email" in current_url:
            logger.info("[WP] Modal de confirmação detectado em ensure_wp_logged.")
            handle_admin_email_confirm(page)
            page.wait_for_timeout(3000)
        
        # Verifica se está logado (adminbar presente)
        if page.locator("#wpadminbar").count() == 0:
            # Pode estar no modal ainda, tenta fechar novamente
            form_check = page.locator("form.admin-email-confirm-form").first
            if form_check.count() > 0:
                logger.info("[WP] Modal ainda presente, tentando fechar novamente...")
                handle_admin_email_confirm(page)
                page.wait_for_timeout(3000)
            
            # Se ainda não tem adminbar, faz login
            if page.locator("#wpadminbar").count() == 0:
                wp_login(page)
    except Exception as e:
        logger.info(f"[WP] Erro em ensure_wp_logged: {e}")
        wp_login(page)

def goto_woo_importer(page):
    logger.info("[WP] Abrindo importador do Woo...")
    base = WP_URL.rstrip("/")
    paths = [
        "/wp-admin/edit.php?post_type=product&page=product_importer",
        "/wp-admin/admin.php?import=woocommerce_products_csv",
        "/wp-admin/tools.php?page=product_importer",
    ]
    for p in paths:
        try:
            page.goto(base + p, wait_until="domcontentloaded", timeout=TIMEOUT_MS)
            page.wait_for_timeout(1000)  # Pausa para modais aparecerem
            
            # Verifica se há modal de confirmação de e-mail
            if page.locator("form.admin-email-confirm-form").count() > 0:
                handle_admin_email_confirm(page)
                page.wait_for_timeout(1000)
                # Tenta navegar novamente após fechar o modal
                page.goto(base + p, wait_until="domcontentloaded", timeout=TIMEOUT_MS)
            
            if page.locator("input[type='file']").first.count():
                return
        except Exception:
            pass
    raise RuntimeError("Não consegui abrir o importador do WooCommerce.")

def importer_step1_upload(page, csv_path: Path):
    logger.info(f"[WP] Upload CSV: {csv_path.name}")
    if page.locator("input#upload[type='file'][name='import']").first.count():
        page.locator("input#upload[type='file'][name='import']").first.set_input_files(str(csv_path))
    else:
        page.locator("input[type='file']").first.set_input_files(str(csv_path))

    updated = False
    try:
        chk = page.locator("#woocommerce-importer-update-existing")
        if chk.count():
            if not chk.is_checked():
                chk.check()
            updated = True
    except Exception:
        pass
    if not updated:
        try:
            chks = page.locator("input[type='checkbox'][name='update_existing'][value='1']")
            if chks.count():
                if not chks.first.is_checked():
                    chks.first.check()
                updated = True
        except Exception:
            pass
    logger.info(f"[WP] Atualizar existentes: {'MARCADO' if updated else 'NÃO CONSEGUI MARCAR'}")

    try:
        if page.locator("input[name='delimiter']").count():
            page.evaluate("el => el.value = ','", page.locator("input[name='delimiter']").first)
    except Exception:
        pass

    submitted = False
    for form_sel in ["form#woocommerce-importer","form.woocommerce-importer",
                     "form[enctype='multipart/form-data']","form"]:
        frm = page.locator(form_sel).first
        if frm.count():
            btn = frm.locator("button[type='submit'], input[type='submit']").first
            if btn.count():
                try:
                    with page.expect_navigation(wait_until="domcontentloaded", timeout=TIMEOUT_MS):
                        btn.click()
                    submitted = True
                    break
                except Exception:
                    try:
                        btn.click()
                        page.wait_for_load_state("domcontentloaded", timeout=45000)
                        submitted = True
                        break
                    except Exception:
                        pass
            try:
                page.evaluate("(f)=>{ if (f.requestSubmit) f.requestSubmit(); else f.submit(); }", frm)
                page.wait_for_load_state("domcontentloaded", timeout=45000)
                submitted = True
                break
            except Exception:
                pass
    if not submitted:
        for txt in ["Continuar","Continue","Próximo","Next"]:
            el = page.locator(f"button:has-text('{txt}'), input[type='submit'][value='{txt}'], a.button:has-text('{txt}')").first
            if el.count():
                try:
                    with page.expect_navigation(wait_until="domcontentloaded", timeout=TIMEOUT_MS):
                        el.click()
                    submitted = True
                    break
                except Exception:
                    try:
                        el.click(force=True)
                        page.wait_for_load_state("domcontentloaded", timeout=45000)
                        submitted = True
                        break
                    except Exception:
                        pass
    if not submitted:
        raise RuntimeError("Não consegui avançar para o mapeamento do importador.")

def importer_step2_mapping_and_run(page):
    page.wait_for_selector("form.wc-progress-form-content.woocommerce-importer", timeout=TIMEOUT_MS)
    form = page.locator("form.wc-progress-form-content.woocommerce-importer").first

    def force_map(row_text: str, option_value: str, alt_texts: List[str] = None):
        alts = alt_texts or []
        row = page.locator("tr").filter(has_text=row_text).first
        if row.count() == 0:
            for t in alts:
                row = page.locator("tr").filter(has_text=t).first
                if row.count(): break
        if row.count():
            sel = row.locator("select").first
            if sel.count():
                try: sel.select_option(option_value)
                except Exception: pass

    force_map("SKU", "sku")
    force_map("Regular price", "regular_price", alt_texts=["Preço normal","Preço","Preço regular"])

    btn = form.locator(
        "button[name='save_step'], button.button-next[type='submit'], "
        "input[type='submit'][name='save_step'], input.button-next[type='submit']"
    ).first

    executed = False
    if btn.count():
        try:
            btn.scroll_into_view_if_needed()
        except Exception:
            pass
        try:
            with page.expect_navigation(wait_until="domcontentloaded", timeout=120000):
                btn.click()
            executed = True
        except Exception:
            try:
                btn.click(force=True)
                executed = True
            except Exception:
                executed = False
    if not executed:
        try:
            page.evaluate("(f)=>{ if (f.requestSubmit) f.requestSubmit(); else f.submit(); }", form)
            executed = True
        except Exception:
            pass
    if not executed:
        for txt in ["Executar o importador","Run the importer","Importar","Iniciar importação","Start Import"]:
            el = page.locator(f"button:has-text('{txt}'), input[type='submit'][value='{txt}'], a.button:has-text('{txt}')").first
            if el.count():
                try:
                    with page.expect_navigation(wait_until="domcontentloaded", timeout=120000):
                        el.click()
                    executed = True
                    break
                except Exception:
                    try:
                        el.click(force=True)
                        executed = True
                        break
                    except Exception:
                        pass
    if not executed:
        raise RuntimeError("Não consegui acionar 'Executar o importador'.")

    try:
        page.wait_for_url(re.compile(r".*step=(import|done).*"), timeout=180000)
    except Exception:
        pass
    try:
        page.wait_for_function("""
            () => {
              const html = (document.body.innerText || '').toLowerCase();
              if (html.includes('import complete') || html.includes('importação concluída') || html.includes('tudo pronto')) return true;
              const doneLi = Array.from(document.querySelectorAll('.wc-progress-steps li')).find(li => /Conclu/i.test(li.innerText));
              if (doneLi && (doneLi.classList.contains('done') || doneLi.classList.contains('active'))) return true;
              const sec = document.querySelector('.woocommerce-importer-done');
              return !!sec;
            }
        """, timeout=600000)
    except Exception:
        pass

# ====================== MAIN (2 abas por vez) ======================
def main():
    setup_logging()     # cria pasta logs/AAAA-MM-DD no INÍCIO e abre handlers em append
    log_run_header()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=HEADLESS,
            slow_mo=SLOWMO,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
                "--lang=pt-BR",
            ]
        )

        current_index = 0   # página 0 = primeira
        page_count_known = None

        while True:
            logger.info(f"===== INÍCIO DO CICLO (página {current_index+1}{'/?' if page_count_known is None else f'/{page_count_known}'}) =====")
            flush_logs()  # garante escrita imediata

            ok_cycle = False
            for cycle_try in range(1, MAX_CYCLE_RETRIES+1):
                ctx = None
                try:
                    ctx = browser.new_context(locale="pt-BR", timezone_id="America/Recife")
                    ctx.route("**/*", _route_block_heavy)
                    page_cds = ctx.new_page()
                    page_wp  = ctx.new_page()
                    for p in (page_cds, page_wp):
                        p.set_default_timeout(TIMEOUT_MS)
                        p.set_default_navigation_timeout(TIMEOUT_MS)

                    # --- CDS ---
                    login_cds(page_cds)
                    goto_cds_list(page_cds)

                    if page_count_known is None:
                        info = datatables_info(page_cds) or {}
                        per_page = int(info.get("length") or 100)
                        page_count_known = int(info.get("pages") or 1)
                        total_records = int(info.get("recordsTotal") or 0)
                        logger.info(f"[CDS] Estimativa inicial: {total_records} itens, {page_count_known} páginas de {per_page}.")
                        flush_logs()

                    logger.info(f"[CDS] Indo para a página {current_index+1}...")
                    go_to_page_index(page_cds, current_index)

                    # raspar
                    sku_idx, price_idx = detect_indices(page_cds)
                    pairs = scrape_current_page_pairs(page_cds, sku_idx, price_idx)
                    logger.info(f"[CDS] Página {current_index+1}: {len(pairs)} itens coletados.")
                    flush_logs()

                    if not pairs:
                        logger.info("[CDS] Nenhum item nesta página — encerrando execução.")
                        ctx.close()
                        ok_cycle = True
                        current_index = page_count_known or (current_index + 1)
                        break

                    csv_path = save_csv_for_pairs(pairs, current_index)

                    # --- WP ---
                    ensure_wp_logged(page_wp)
                    goto_woo_importer(page_wp)
                    importer_step1_upload(page_wp, csv_path)
                    importer_step2_mapping_and_run(page_wp)
                    logger.info("[WP] Importação concluída para esta página.")

                    # registra SKUs importados no CSV de logs (append imediato)
                    append_skus_to_run_csv(pairs, current_index, csv_path)
                    logger.info(f"[LOG] {len(pairs)} SKUs adicionados em: {RUN_SKUS_PATH.name}")
                    flush_logs()

                    # próxima?
                    has_next = has_next_page(page_cds)
                    logger.info(f"[CDS] Há próxima página? {'SIM' if has_next else 'NÃO'}")

                    ctx.close()
                    logger.info("[CICLO] Abas fechadas. (novo login no próximo ciclo)")
                    ok_cycle = True
                    flush_logs()

                    if not has_next:
                        logger.info("[OK] Última página processada. Fluxo finalizado.")
                        flush_logs()
                        return
                    current_index += 1
                    break
                except Exception as e:
                    logger.exception(f"[CICLO] Falhou (tentativa {cycle_try}/{MAX_CYCLE_RETRIES}): {e}")
                    try:
                        if ctx: ctx.close()
                    except Exception:
                        pass
                    flush_logs()
                    if cycle_try == MAX_CYCLE_RETRIES:
                        raise
                    else:
                        logger.info("[CICLO] Recomeçando ciclo desta página...")
                        flush_logs()
                        continue

            if not ok_cycle:
                break

if __name__ == "__main__":
    main()

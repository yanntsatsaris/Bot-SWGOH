import sys
import os
import platform
import re
import time

sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

if __name__ == "__main__":
    if len(sys.argv) >= 5:
        print(f"[WORKER] Lancement du script meta pour {sys.argv[1]} ({sys.argv[3]} - {sys.argv[4]})...", flush=True)

from seleniumbase import SB

def scrape(target_url, output_file, format_type, mode):
    print(f"[WORKER] Démarrage de la fonction scrape...")
    
    project_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if not os.path.exists(project_dir):
        project_dir = os.getcwd()
        
    is_windows = (platform.system() == "Windows")
    if not is_windows:
        os.environ["HOME"] = project_dir
        os.environ["XDG_CONFIG_HOME"] = os.path.join(project_dir, ".config")
    
    display = None
    exit_code = 1
    try:
        if not is_windows:
            from pyvirtualdisplay import Display
            display = Display(visible=0, size=(1920, 1080))
            display.start()
        
        profile_dir = os.path.join(project_dir, "chrome_profile")
        
        print(f"[WORKER] Lancement de SeleniumBase...")
        with SB(uc=True, headless=False, user_data_dir=profile_dir) as sb:
            print("[WORKER] Navigateur démarré. Chargement de la page...")
            sb.uc_open_with_reconnect(target_url, reconnect_time=4)
            
            quick_check = sb.get_page_source()
            cloudflare_present = (
                "Just a moment" in quick_check
                or "cf-turnstile" in quick_check
                or "Checking your browser" in quick_check
            )
            
            if cloudflare_present:
                print("[WORKER] Cloudflare détecté, tentative de clic...")
                try:
                    sb.uc_gui_click_captcha()
                except:
                    pass
                sb.sleep(8)
            else:
                sb.sleep(3)
                
            # Attente active du chargement initial du tableau
            for _ in range(20):
                if sb.is_element_visible("table"):
                    break
                sb.sleep(0.5)

            print(f"[WORKER] Interaction avec l'UI pour {format_type} et {mode}...")
            
            # Le site n'est PAS une SPA, ce sont des liens <a> normaux !
            # 1. Obtenir l'URL de la bonne saison
            print(f"[WORKER] Recherche de la saison pour le format {format_type}...")
            
            # Les liens sont cachés dans le menu déroulant, find_element() va timeout car ils ne sont pas visibles.
            # On utilise BeautifulSoup pour lire le DOM brut sans se soucier de la visibilité !
            from bs4 import BeautifulSoup

            # Attente active : le menu des saisons peut arriver après le tableau
            season_hrefs = []
            for _ in range(20):
                html = sb.get_page_source()
                soup = BeautifulSoup(html, 'html.parser')
                # La saison en cours pointe vers /gac/squads/ sans season_id
                season_links = [a for a in soup.find_all('a') if (a.get('href') or "").startswith("/gac/squads/")]
                for a in season_links:
                    label = " ".join(a.get_text(" ").split())
                    href = a.get('href')
                    if re.fullmatch(rf"\d+ - {format_type}", label) and href not in season_hrefs:
                        season_hrefs.append(href)
                if season_hrefs:
                    break
                sb.sleep(0.5)

            season_hrefs = season_hrefs[:5]  # Les 5 dernières saisons de ce format

            if not season_hrefs:
                # Diagnostic : ce que le navigateur voit réellement
                title = soup.title.get_text(strip=True) if soup.title else None
                markers = [m for m in ("Just a moment", "cf-turnstile", "Checking your browser") if m in html]
                labels = [" ".join(a.get_text(" ").split()) for a in season_links[:8]]
                print(f"[WORKER] Diagnostic : titre={title!r} taille={len(html)} cloudflare={markers}")
                print(f"[WORKER] Diagnostic : {len(season_links)} liens de saison, libellés={labels}")
                raise Exception(f"Aucun lien pour le format {format_type} introuvable dans le DOM.")

            print(f"[WORKER] URLs de saisons trouvées : {season_hrefs}")
            
            all_htmls = []
            
            for idx, base_href in enumerate(season_hrefs):
                final_url = base_href
                if "?" in final_url:
                    final_url += "&cutoff=0"
                else:
                    final_url += "?cutoff=0"
                    
                if mode.lower() == "attack":
                    final_url += "&perspective=attack"
                        
                # Sécurité: si l'URL est relative, on s'assure d'avoir l'absolue
                if final_url.startswith('/'):
                    final_url = "https://swgoh.gg" + final_url
                    
                print(f"[WORKER] Navigation vers l'URL finale : {final_url}")
                # On navigue vers la nouvelle page (qui va recharger entièrement)
                sb.uc_open_with_reconnect(final_url, reconnect_time=4)
                
                # On revérifie si Cloudflare nous a bloqué au rechargement de page
                quick_check_2 = sb.get_page_source()
                cloudflare_present_2 = (
                    "Just a moment" in quick_check_2
                    or "cf-turnstile" in quick_check_2
                    or "Checking your browser" in quick_check_2
                )
                
                if cloudflare_present_2:
                    print(f"[WORKER] Cloudflare détecté après navigation sur {final_url}, tentative de clic...")
                    try:
                        sb.uc_gui_click_captcha()
                    except:
                        pass
                    sb.sleep(8)
                else:
                    sb.sleep(3)
                
                # Attente active du chargement du tableau sur la nouvelle page
                table_found = False
                for _ in range(20):
                    if sb.is_element_visible("table.stat-table"):
                        table_found = True
                        break
                    sb.sleep(0.5)
                    
                if not table_found:
                    print(f"[WORKER] ATTENTION: La table 'table.stat-table' n'est jamais apparue sur l'URL {final_url}. On ignore cette saison.")
                    continue
                    
                sb.sleep(2) # Petit buffer
                
                print(f"[WORKER] Récupération du code source HTML pour {final_url}...")
                page_html = sb.get_page_source()
                # On injecte l'index de la saison pour le parseur
                marker = f"<div id='season-index-{idx}'></div>"
                all_htmls.append(marker + "\n" + page_html)
                
            if not all_htmls:
                raise Exception("Aucune des saisons n'a pu être chargée correctement.")

            print("[WORKER] Sauvegarde des HTML combinés...")
            # On combine les HTML pour que le parseur trouve plusieurs tables
            page_source = "\n<hr>\n".join(all_htmls)
            
            with open(output_file, 'w', encoding='utf-8') as f:
                f.write(page_source)
                
            print(f"[WORKER] Terminé. Fichier sauvegardé : {output_file}")
            exit_code = 0
    except Exception as e:
        print(f"ERREUR CRITIQUE: {e}")
        exit_code = 1
    finally:
        if display is not None:
            try:
                display.stop()
            except:
                pass
        sys.exit(exit_code)

if __name__ == "__main__":
    if len(sys.argv) < 5:
        print("Usage: python meta_sb_worker.py <url> <output_file> <format_type> <mode>")
        sys.exit(1)
        
    url = sys.argv[1]
    out = sys.argv[2]
    fmt = sys.argv[3]
    md = sys.argv[4]
    scrape(url, out, fmt, md)

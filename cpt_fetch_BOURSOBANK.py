#!/usr/bin/env python3
"""
cpt_fetch_BOURSOBANK.py - Récupération automatique des données BoursoBank

Login automatique (GPG) avec clavier virtuel OCR (pytesseract), export CSV
comptes bancaires et titres, impression PDF.

Prérequis:
- pip install playwright pytesseract Pillow
- playwright install chrome
- tesseract installé (Linux: apt install tesseract-ocr ;
                     Mac Ventura: port install tesseract ;
                     Mac Sonoma+: brew install tesseract)

Usage:
  ./cpt_fetch_BOURSOBANK.py           # Mode normal
  ./cpt_fetch_BOURSOBANK.py -v        # Mode verbeux

Fichiers générés:
  - dropbox/BOURSOBANK/export_compte_principal.csv (opérations compte chèque)
  - dropbox/BOURSOBANK/export_livret_bourso.csv (opérations livret)
  - dropbox/BOURSOBANK/export-operations-*.csv (mouvements titres horodatés)
  - dropbox/BOURSOBANK/export-positions-instantanees-*.csv (positions titres)
  - dropbox/BOURSOBANK/Portefeuille - BoursoBank.pdf (solde Espèces portefeuille)
  - dropbox/BOURSOBANK/Mes Comptes - BoursoBank.pdf (soldes tous comptes)
"""

import sys
import json
import base64
import time
from pathlib import Path
from datetime import datetime, timedelta

from inc_fetch import BaseFetcher, fetch_main, tesseract_install_hint, ensure_tesseract_cmd, config
from inc_format import site_name_from_file, base_dir

SITE = site_name_from_file(__file__)

# ============================================================================
# DESCRIPTION (consommée par la GUI onglet Sites)
# ============================================================================

DESCRIPTION = """BoursoBank — tous les comptes (chèque, livret, portefeuille titres).

══════ Configuration ══════

Jusqu'à 4 comptes (1 principal + 1 épargne + 1 portefeuille + 1 Réserve auto) ;
1 seul par slot (1 chèque, 1 livret, 1 titres). Champ technique (onglet Comptes) :

- Numéro : colonne "accountNum" du CSV exporté (export_compte_principal.csv,
  export_livret_bourso.csv). À défaut de correspondance, le libellé du relevé
  (accountLabel) est utilisé.

══════ 2FA ══════

Occasionnel (premier login ou session expirée).

Procédure :
1. Le script remplit les identifiants (clavier virtuel OCR)
2. L'alerte s'affiche dans le terminal
3. Confirmer la notification sur l'app mobile BoursoBank
4. Le script détecte la connexion et poursuit la collecte

══════ Collecte manuelle de secours ══════

1. Opérations compte chèque
   clients.boursobank.com/compte/cav/ → Exporter
   → renommer export_compte_principal.csv

2. Opérations livret
   .../compte/epargne/ → Exporter
   → renommer export_livret_bourso.csv

3. Opérations titres
   .../bourse/mouvements → Exporter → export-operations-*.csv

4. Positions
   .../bourse/portefeuille → Exporter → positions.csv

5. Soldes (tous comptes)
   Accueil → Imprimer → Mes Comptes - BoursoBank.pdf

6. Solde Réserve
   .../bourse/portefeuille → Imprimer → Portefeuille - BoursoBank.pdf
   → dropbox/BOURSOBANK/"""


# ============================================================================
# CONFIGURATION
# ============================================================================

# Comptes BB : chargés depuis config_accounts.json
_ACCOUNTS_JSON = base_dir() / 'config_accounts.json'
with open(_ACCOUNTS_JSON, 'r', encoding='utf-8') as _f:
    _bb_config = json.load(_f).get(SITE, {})
_BB_ACCOUNTS = {
    a['numero']: a['name']
    for a in _bb_config.get('accounts', [])
    if 'numero' in a
}

TIMEOUT_PAGE = 15000  # ms

# Période de collecte, en JOURS. Réglable par `[BOURSOBANK] max_days_back` dans
# config.ini — convention partagée avec BTC/DEGIRO/KRAKEN/eToro/WISE.
# Remplace l'ancienne `COLLECTION_MONTHS = 6`, qui était un LEURRE : rien ne la
# lisait, la vraie période était un `timedelta(days=180)` en dur dans
# get_date_range(). La modifier ne changeait donc rien (constaté s.228).
# fallback=180 = strictement le comportement d'avant.
MAX_DAYS_BACK = config.getint(SITE, 'max_days_back', fallback=180)

# Clavier téléphonique : lettre → chiffre
PHONE_LETTERS = {
    'A': '2', 'B': '2', 'C': '2',
    'D': '3', 'E': '3', 'F': '3',
    'G': '4', 'H': '4', 'I': '4',
    'J': '5', 'K': '5', 'L': '5',
    'M': '6', 'N': '6', 'O': '6',
    'P': '7', 'Q': '7', 'R': '7', 'S': '7',
    'T': '8', 'U': '8', 'V': '8',
    'W': '9', 'X': '9', 'Y': '9', 'Z': '9',
}


def get_date_range():
    """Calcule les dates de début et fin pour la collecte (MAX_DAYS_BACK jours)."""
    end_date = datetime.now()
    start_date = end_date - timedelta(days=MAX_DAYS_BACK)
    return start_date.strftime("%d/%m/%Y"), end_date.strftime("%d/%m/%Y")


class BbFetcher(BaseFetcher):
    def __init__(self, verbose=False):
        super().__init__(caller_file=__file__, verbose=verbose, viewport={"width": 1400, "height": 1000})

    def wait_for_login(self, username, password):
        """Navigue vers /connexion/ et gère le login si nécessaire.

        Args:
            username: Identifiant BoursoBank
            password: Mot de passe (chiffres pour clavier virtuel)

        Returns:
            True si connecté, False sinon
        """
        self.logger.info("Vérification session...")
        self.page.goto(f"{self.base_url}/connexion/", wait_until="domcontentloaded", timeout=30000)
        time.sleep(2)

        # Vérifier si déjà connecté (redirigé hors de /connexion)
        current_url = self.page.url
        if '/connexion' not in current_url:
            # Vérifier si la page de sécurisation est affichée
            if '/securisation' in current_url:
                self.logger.info("Session active mais sécurisation requise")
                return self._handle_securisation()
            self.logger.info("Session active (profil Chrome)")
            return True

        # Login requis — retry avec nouveau clavier randomisé.
        # Plafond à 2 : BoursoBank bloque le compte 15 min après 3 échecs
        # d'identification consécutifs. On garde donc une marge d'un essai
        # (auto-login OCR) avant de basculer sur le login manuel visible,
        # sans jamais risquer le 3e échec automatique.
        max_retries = 2
        for attempt in range(1, max_retries + 1):
            if attempt > 1:
                self.logger.info(f"Tentative {attempt}/{max_retries} (nouveau clavier randomisé)")
                time.sleep(2)

            result = self._try_login_once(username, password)

            if result == 'success':
                if attempt > 1:
                    self.logger.info(f"Connexion réussie à la tentative {attempt}")
                return True
            elif result == 'invalid':
                if attempt < max_retries:
                    self.logger.warning(f"Tentative {attempt} échouée (OCR), retry...")
                    continue
                else:
                    self.logger.error(f"Échec après {max_retries} tentatives")
                    # Filet : auto-login OCR épuisé → login manuel VISIBLE.
                    if self.prompt_manual_login(
                            f"{self.base_url}/connexion/",
                            lambda: '/connexion' not in self.page.evaluate("window.location.href")):
                        # une sécurisation peut suivre (comme en session active)
                        if '/securisation' in self.page.evaluate("window.location.href"):
                            return self._handle_securisation()
                        return True
                    return False
            else:  # 'error'
                self.logger.error("Erreur fatale (non liée à l'OCR)")
                return False

        return False

    def _try_login_once(self, username, password):
        """Tentative de connexion unique.

        Returns:
            'success', 'invalid' (OCR incorrect), ou 'error'
        """
        try:
            # Page connexion
            self.logger.info("Page connexion - Saisie identifiant")
            self.page.goto(f"{self.base_url}/connexion/", wait_until="domcontentloaded", timeout=30000)
            time.sleep(2)

            self._dismiss_cookies()

            # Saisir l'identifiant
            username_field = self.page.locator("#form_clientNumber")
            username_field.wait_for(state="visible", timeout=TIMEOUT_PAGE)
            username_field.fill(username)

            # Cliquer sur Suivant
            next_button = self.page.locator("button[data-login-id-submit]")
            next_button.click()
            self.logger.info("Identifiant saisi")
            time.sleep(2)

            # Page mot de passe — clavier virtuel
            self.logger.info("Page mot de passe - Clavier virtuel")

            # Décoder le clavier virtuel avec OCR
            keyboard_map = self._decode_keyboard_matrix()

            if len(keyboard_map) < 8:
                self.logger.warning(f"Clavier incomplet ({len(keyboard_map)}/10)")

            # Saisir le mot de passe
            for digit in password:
                if not self._click_virtual_keyboard_digit(digit, keyboard_map):
                    self.logger.error(f"Échec saisie chiffre: {digit}")
                    return 'invalid'

            self.logger.info("Mot de passe saisi")

            # Cliquer sur "Je me connecte"
            login_button = self.page.locator("button[type='submit']")
            login_button.click()
            self.logger.info("Connexion en cours...")

            # Attendre que la page change (sortie de /connexion)
            try:
                self.page.wait_for_function(
                    "() => !window.location.href.includes('/connexion')",
                    timeout=15000
                )
                time.sleep(2)
            except Exception:
                self.logger.warning("Timeout: URL n'a pas changé après 15s")

                # Vérifier si erreur "identifiant ou mot de passe invalide"
                error_loc = self.page.locator("//*[contains(text(), 'Identifiant') and contains(text(), 'invalide')]")
                if error_loc.count() > 0:
                    self.logger.warning("Message 'identifiant ou mot de passe invalide' détecté")
                    return 'invalid'

                # Toujours sur page de connexion = échec
                if '/connexion' in self.page.url:
                    self.logger.warning("Toujours sur la page de connexion")
                    return 'invalid'

                return 'error'

            # Double vérification
            if '/connexion' in self.page.url:
                self.logger.warning("Toujours sur la page de connexion après tentative")
                return 'invalid'

            # Vérifier si sécurisation ou 2FA est nécessaire
            if '/securisation' in self.page.url:
                if not self._handle_securisation():
                    return 'error'
            elif not self._is_on_dashboard():
                if not self._wait_for_2fa():
                    return 'error'

            self.logger.info("Connexion réussie")
            return 'success'

        except Exception as e:
            self.logger.error(f"Erreur connexion: {e}")
            return 'error'

    def _dismiss_cookies(self):
        """Accepte le popup cookies si présent."""
        try:
            cookie_btn = self.page.locator(
                "//*[contains(text(), 'Tout accepter') or contains(text(), 'tout accepter')]"
            )
            cookie_btn.first.click(timeout=3000)
            self.logger.info("Cookies acceptés")
            time.sleep(1)
        except Exception:
            pass

    def _is_on_dashboard(self):
        """Détecte si on est sur le dashboard BoursoBank (pas en auth/2FA)."""
        url = self.page.url
        auth_paths = [
            '/connexion', '/login', '/securite', '/securisation',
            '/confirmation', '/auth'
        ]
        if any(p in url for p in auth_paths):
            return False
        if 'boursobank.com' not in url:
            return False
        # Vérifier qu'il y a du contenu dashboard (pas juste une page vide)
        try:
            return self.page.locator("a[href*='/compte/']").count() > 0
        except Exception:
            return False

    def _handle_securisation(self):
        """Gère le flow de sécurisation BoursoBank (nouvel appareil).

        Étape 1 : /securisation → clic "Suivant"
        Étape 2 : /securisation/validation → clic "Poursuivre"
        Étape 3 : attente validation 2FA sur mobile

        Returns:
            True si la sécurisation est complétée, False si timeout/erreur
        """
        self.logger.info("Page sécurisation détectée (nouvel appareil)")

        self._dismiss_cookies()

        # Étape 1 : cliquer "Suivant" sur /securisation
        try:
            suivant_btn = self.page.locator(
                "button:has-text('Suivant'), a:has-text('Suivant')"
            )
            suivant_btn.first.wait_for(state="visible", timeout=5000)
            suivant_btn.first.click()
            self.logger.info("Étape 1/3 : Suivant")
            time.sleep(3)
        except Exception as e:
            self.logger.warning(f"Bouton Suivant non trouvé: {e}")

        # Étape 2 : cliquer "Poursuivre" sur /securisation/validation
        try:
            poursuivre_btn = self.page.locator(
                "button:has-text('Poursuivre'), a:has-text('Poursuivre')"
            )
            poursuivre_btn.first.wait_for(state="visible", timeout=5000)
            poursuivre_btn.first.click()
            self.logger.info("Étape 2/3 : Poursuivre")
            time.sleep(3)
        except Exception as e:
            self.logger.warning(f"Bouton Poursuivre non trouvé: {e}")

        # Étape 3 : cliquer "Envoyer une notification à mon appareil"
        try:
            notif_btn = self.page.locator(
                "button:has-text('Envoyer une notification'), "
                "a:has-text('Envoyer une notification')"
            )
            notif_btn.first.wait_for(state="visible", timeout=5000)
            notif_btn.first.click()
            self.logger.alert("VALIDATION 2FA — Notification envoyée, valide sur l'appli mobile BoursoBank")
            time.sleep(3)
        except Exception as e:
            self.logger.warning(f"Bouton notification non trouvé: {e}")

        # Attendre la validation 2FA sur mobile
        return self._wait_for_2fa()

    def _wait_for_2fa(self):
        """Attend la validation 2FA par l'utilisateur sur l'app mobile.

        Mode passif uniquement : observe l'URL sans naviguer pour ne pas
        interférer avec le flow de sécurisation BoursoBank.
        Après 60s, tente un reload (pas une navigation) pour forcer la
        détection si la page ne redirige pas automatiquement.

        Returns:
            True si connecté, False si timeout
        """
        TIMEOUT_2FA = 300  # 5 minutes : demande mobile à accepter, nouvel appareil compris
        RELOAD_AFTER = 60  # Reload (pas navigation) après 60s
        RELOAD_INTERVAL = 20

        self.logger.alert("VALIDATION 2FA — Valide sur l'appli mobile BoursoBank")

        start_time = time.time()
        last_url = ""
        last_reload = 0

        while time.time() - start_time < TIMEOUT_2FA:
            elapsed = time.time() - start_time
            current_url = self.page.url

            if current_url != last_url:
                self.logger.debug(f"  URL: {current_url}")
                last_url = current_url

            # Vérification passive : on est sur le dashboard ?
            if self._is_on_dashboard():
                self.logger.info(f"2FA validée ({int(elapsed)}s)")
                self.logger.user_done()
                time.sleep(2)
                return True

            # Vérifier les autres onglets
            for p in self.context.pages:
                if p != self.page and 'boursobank.com' in p.url:
                    if not any(x in p.url for x in ['/connexion', '/securisation']):
                        self.page = p
                        if self._is_on_dashboard():
                            self.logger.info(f"2FA validée ({int(elapsed)}s, nouvel onglet)")
                            time.sleep(2)
                            return True

            # Après 60s, reload la page courante (pas de navigation vers une autre URL)
            if elapsed > RELOAD_AFTER and elapsed - last_reload > RELOAD_INTERVAL:
                last_reload = elapsed
                try:
                    self.page.reload(wait_until="domcontentloaded", timeout=10000)
                    time.sleep(2)
                    if self._is_on_dashboard():
                        self.logger.info(f"2FA validée ({int(elapsed)}s)")
                        return True
                    self.logger.debug(f"  En attente 2FA ({int(elapsed)}s)...")
                except Exception:
                    pass

            time.sleep(3)

        self.logger.error(f"Timeout 2FA après {TIMEOUT_2FA}s")
        return False

    def _decode_keyboard_matrix(self):
        """Décode le clavier virtuel BoursoBank en utilisant OCR.

        Approche en 3 phases :
        1. OCR chiffre (partie haute) + OCR lettres (partie basse) pour chaque bouton
        2. Construction du mapping : lettres font foi pour 2-9, OCR chiffre en fallback
        3. Attribution de 0 et 1 aux boutons sans lettres

        Returns:
            dict: mapping {chiffre: data-matrix-key}
        """
        try:
            import pytesseract
            from PIL import Image, ImageEnhance
        except ImportError:
            self.logger.error(tesseract_install_hint())
            return {}

        # Configure pytesseract.tesseract_cmd avec auto-détection — le
        # subprocess `tesseract` peut être hors PATH (cas CLI Mac sans
        # /opt/local/bin chargé), auquel cas pytesseract chercherait
        # `tesseract` dans le PATH et plante.
        if not ensure_tesseract_cmd():
            self.logger.error(tesseract_install_hint())
            return {}

        try:
            # Attendre que le clavier soit chargé
            self.page.locator("button[data-matrix-key]").first.wait_for(
                state="visible", timeout=10000
            )
            time.sleep(2)

            # Trouver tous les boutons du clavier
            buttons = self.page.locator("button[data-matrix-key]").all()

            if len(buttons) < 10:
                self.logger.error(f"Seulement {len(buttons)} boutons trouvés (attendu: 10)")
                return {}

            self.logger.info(f"Décodage de {len(buttons)} touches du clavier virtuel")

            # Screenshot complet une fois
            screenshot_path = self.logs_dir / 'debug' / 'bb_keyboard_full.png'
            screenshot_path.parent.mkdir(parents=True, exist_ok=True)
            self.page.screenshot(path=str(screenshot_path))
            full_screenshot = Image.open(screenshot_path)

            # Sur écran Retina (Mac), Playwright/Chromium capture le screenshot
            # à la résolution physique (devicePixelRatio = 2) mais
            # `bounding_box()` retourne des coords CSS (1×). Sans correction,
            # `crop(x, y, x+w, y+h)` cible un quart de bouton en haut-gauche
            # → l'OCR ne voit ni chiffres ni lettres (0/10 sur Mac Retina).
            viewport = self.page.viewport_size
            scale = (full_screenshot.width / viewport['width']) if viewport else 1.0
            self.logger.info(
                f"Screenshot scale {scale:.2f}× (viewport "
                f"{viewport['width'] if viewport else '?'}px → image "
                f"{full_screenshot.width}px)")

            # ── Phase 1 : Collecter OCR chiffre + OCR lettres pour chaque bouton ──
            button_data = []  # (matrix_key, button, digit_ocr, letter_digit)

            for button in buttons:
                try:
                    matrix_key = button.get_attribute('data-matrix-key')

                    img_element = button.locator('img')
                    if img_element.count() == 0:
                        continue
                    src = img_element.get_attribute('src')
                    if not src or not src.startswith('data:image/svg+xml;base64,'):
                        continue

                    box = button.bounding_box()
                    if not box:
                        continue

                    # Appliquer le scale Retina (CSS coords → pixels image)
                    if scale != 1.0:
                        box = {k: v * scale for k, v in box.items()}

                    # OCR du chiffre (partie haute)
                    digit_ocr = self._ocr_button_digit(
                        box, full_screenshot, pytesseract, Image, ImageEnhance
                    )

                    # OCR des lettres (partie basse) → identification par clavier téléphonique
                    letter_digit = self._ocr_button_letters(
                        box, full_screenshot, pytesseract, Image, ImageEnhance
                    )

                    self.logger.debug(
                        f"  Touche {matrix_key}: chiffre_OCR={digit_ocr or '?'}, "
                        f"lettres→{letter_digit or 'aucune'}"
                    )

                    button_data.append((matrix_key, button, digit_ocr, letter_digit))

                    # Debug: sauvegarder images
                    if self.debug:
                        x, y, w, h = box['x'], box['y'], box['width'], box['height']
                        full_btn = full_screenshot.crop((x, y, x + w, y + int(h * 0.95)))
                        label = letter_digit or digit_ocr or '?'
                        full_btn.save(
                            self.logs_dir / 'debug' / f"keyboard_full_{matrix_key}_{label}.png"
                        )

                except Exception as e:
                    self.logger.debug(f"  Erreur décodage bouton: {e}")
                    continue

            # ── Phase 2 : Construire le mapping (lettres font foi pour 2-9) ──
            keyboard_map = {}
            no_letter_buttons = []  # boutons sans lettres détectées (candidats 0/1)

            for matrix_key, button, digit_ocr, letter_digit in button_data:
                if letter_digit:
                    # Les lettres identifient le chiffre sans ambiguïté
                    if letter_digit != digit_ocr:
                        self.logger.info(
                            f"  Correction {matrix_key}: OCR={digit_ocr} → lettres={letter_digit}"
                        )
                    if letter_digit in keyboard_map:
                        self.logger.warning(
                            f"  Doublon lettres '{letter_digit}' sur "
                            f"{keyboard_map[letter_digit]} et {matrix_key}"
                        )
                    keyboard_map[letter_digit] = matrix_key
                else:
                    no_letter_buttons.append((matrix_key, button, digit_ocr))

            # ── Phase 3 : Attribuer 0 et 1 aux boutons sans lettres ──
            if len(no_letter_buttons) == 2:
                mk1, btn1, d1 = no_letter_buttons[0]
                mk2, btn2, d2 = no_letter_buttons[1]

                # Cas simple : l'OCR a correctement identifié l'un des deux
                if d1 == '0' and d2 != '0':
                    keyboard_map['0'] = mk1
                    keyboard_map['1'] = mk2
                elif d2 == '0' and d1 != '0':
                    keyboard_map['0'] = mk2
                    keyboard_map['1'] = mk1
                elif d1 == '1' and d2 != '1':
                    keyboard_map['1'] = mk1
                    keyboard_map['0'] = mk2
                elif d2 == '1' and d1 != '1':
                    keyboard_map['1'] = mk2
                    keyboard_map['0'] = mk1
                else:
                    # OCR indécis : utiliser la densité de pixels
                    # '0' = ovale fermé (plus de pixels), '1' = trait fin (moins de pixels)
                    px1 = self._count_digit_pixels(btn1, full_screenshot, scale=scale)
                    px2 = self._count_digit_pixels(btn2, full_screenshot, scale=scale)
                    self.logger.debug(f"  Pixels 0/1: {mk1}={px1}, {mk2}={px2}")
                    if px1 > px2:
                        keyboard_map['0'] = mk1
                        keyboard_map['1'] = mk2
                    else:
                        keyboard_map['0'] = mk2
                        keyboard_map['1'] = mk1
                    self.logger.info(
                        f"  Attribution pixels: 0→{keyboard_map['0']}, 1→{keyboard_map['1']}"
                    )
            elif len(no_letter_buttons) == 1:
                mk, btn, d = no_letter_buttons[0]
                missing = {'0', '1'} - set(keyboard_map.keys())
                if len(missing) == 1:
                    keyboard_map[missing.pop()] = mk
            elif len(no_letter_buttons) > 2:
                # Fallback : OCR lettres a échoué pour certains boutons 2-9
                self.logger.warning(
                    f"  {len(no_letter_buttons)} boutons sans lettres "
                    f"(attendu: 2) — utilisation OCR chiffre en fallback"
                )
                for mk, btn, d in no_letter_buttons:
                    if d and d not in keyboard_map:
                        keyboard_map[d] = mk

            if len(keyboard_map) == 10:
                self.logger.info(f"Clavier décodé: 10 chiffres")
            else:
                self.logger.warning(f"Clavier incomplet: {len(keyboard_map)}/10 chiffres")

            return keyboard_map

        except Exception as e:
            self.logger.error(f"Erreur décodage clavier: {e}")
            return {}

    def _ocr_button_digit(self, box, full_screenshot, pytesseract, Image, ImageEnhance):
        """OCR du chiffre dans la partie haute d'un bouton.

        Returns:
            str: chiffre détecté ('0'-'9') ou ''
        """
        x, y, w, h = box['x'], box['y'], box['width'], box['height']

        for crop_ratio in [0.5, 0.85]:
            margin_sides = int(w * 0.15)
            margin_top = int(h * 0.05)
            crop_height = int(h * crop_ratio)

            img = full_screenshot.crop((
                x + margin_sides, y + margin_top,
                x + w - margin_sides, y + margin_top + crop_height
            ))

            img = img.convert('L')
            img_w, img_h = img.size
            img = img.resize((img_w * 2, img_h * 2), Image.Resampling.LANCZOS)
            enhancer = ImageEnhance.Contrast(img)
            img = enhancer.enhance(2.5)
            img = img.point(lambda p: 255 if p > 120 else 0)

            for ocr_config in [
                r'--oem 3 --psm 10 -c tessedit_char_whitelist=0123456789',
                r'--oem 3 --psm 8 -c tessedit_char_whitelist=0123456789',
            ]:
                result = pytesseract.image_to_string(img, config=ocr_config).strip()
                result = ''.join(c for c in result if c.isdigit())
                if result and len(result) == 1:
                    return result

        return ''

    def _ocr_button_letters(self, box, full_screenshot, pytesseract, Image, ImageEnhance):
        """OCR des lettres dans la partie basse d'un bouton.

        Sur un clavier téléphonique : 2=ABC, 3=DEF, ..., 9=WXYZ.
        0 et 1 n'ont pas de lettres.

        Returns:
            str: chiffre déduit des lettres ('2'-'9') ou None
        """
        x, y, w, h = box['x'], box['y'], box['width'], box['height']
        margin_sides = int(w * 0.1)
        top_offset = int(h * 0.5)

        img = full_screenshot.crop((
            x + margin_sides, y + top_offset,
            x + w - margin_sides, y + h - int(h * 0.05)
        ))

        img = img.convert('L')
        img = img.resize((img.width * 3, img.height * 3), Image.Resampling.LANCZOS)
        enhancer = ImageEnhance.Contrast(img)
        img = enhancer.enhance(2.5)
        img = img.point(lambda p: 255 if p > 120 else 0)

        for psm in [7, 8, 13]:
            result = pytesseract.image_to_string(
                img,
                config=f'--oem 3 --psm {psm} -c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ'
            ).strip()
            letters = ''.join(c for c in result if c.isalpha() and c.isupper())
            # Seuil OS-aware. Sur un vrai bouton phone keypad il y a 3-4
            # lettres (ABC, DEF, GHI, JKL, MNO, PQRS, TUV, WXYZ) ; le bouton
            # "1" n'a PAS de lettres.
            # - Mac : tesseract détecte parfois 1 lettre parasite dans la
            #   zone vide sous le "1" → seuil 2 pour éviter le faux positif
            #   (sinon "1" est classé comme "4" si la lettre parasite est
            #   un G, etc., créant un doublon).
            # - Linux : OCR plus stable historiquement (TNR pipe DEV jamais
            #   incident) → seuil 1 conservé pour ne pas régresser sur des
            #   boutons où tesseract ne lit qu'une lettre sur 3.
            min_letters = 2 if sys.platform == 'darwin' else 1
            if len(letters) >= min_letters:
                # Vote majoritaire sur les lettres reconnues
                digit_votes = {}
                for letter in letters:
                    d = PHONE_LETTERS.get(letter)
                    if d:
                        digit_votes[d] = digit_votes.get(d, 0) + 1
                if digit_votes:
                    return max(digit_votes, key=digit_votes.get)

        return None

    def _count_digit_pixels(self, button, full_screenshot, scale=1.0):
        """Compte les pixels noirs dans la zone chiffre d'un bouton.

        Utilisé pour distinguer 0 (ovale, beaucoup de pixels) de 1 (trait, peu de pixels).

        Args:
            scale: facteur d'échelle CSS → image (Retina Mac : ~2.0).
        """
        box = button.bounding_box()
        if not box:
            return 0
        from PIL import Image
        x = box['x'] * scale
        y = box['y'] * scale
        w = box['width'] * scale
        h = box['height'] * scale
        margin_sides = int(w * 0.15)
        margin_top = int(h * 0.05)
        crop_height = int(h * 0.5)

        img = full_screenshot.crop((
            x + margin_sides, y + margin_top,
            x + w - margin_sides, y + margin_top + crop_height
        ))
        img = img.convert('L')
        img = img.point(lambda p: 0 if p < 128 else 255)
        return sum(1 for p in img.getdata() if p == 0)

    def _click_virtual_keyboard_digit(self, digit, keyboard_map):
        """Clique sur un chiffre du clavier virtuel.

        Args:
            digit: chiffre à cliquer (str)
            keyboard_map: mapping {chiffre: data-matrix-key}

        Returns:
            True si succès, False sinon
        """
        if digit not in keyboard_map:
            self.logger.error(f"Chiffre {digit} non trouvé dans le clavier")
            return False

        try:
            matrix_key = keyboard_map[digit]
            button = self.page.locator(f"button[data-matrix-key='{matrix_key}']")
            button.click()
            time.sleep(0.3)
            self.logger.debug(f"Clic chiffre: {digit}")
            return True
        except Exception as e:
            self.logger.error(f"Erreur clic chiffre {digit}: {e}")
            return False

    def _click_and_download(self, locator, label, timeout=30):
        """Clic sur un lien/bouton et attente du download avec détection HTTP 401/403.

        Écoute les réponses HTTP en parallèle. Échoue immédiatement si 401/403
        au lieu d'attendre le timeout complet.

        Args:
            locator: Playwright Locator à cliquer
            label: Label pour les logs
            timeout: Timeout en secondes (défaut 30)

        Returns:
            Download object ou None si échec
        """
        download_obj = [None]
        http_error = [None]

        def on_download(dl):
            download_obj[0] = dl

        def on_response(resp):
            if resp.status in (401, 403) and not http_error[0]:
                http_error[0] = (resp.status, resp.url)

        self.page.on("download", on_download)
        self.page.on("response", on_response)

        try:
            locator.click(force=True)

            deadline = time.time() + timeout
            while time.time() < deadline:
                if download_obj[0]:
                    return download_obj[0]
                if http_error[0]:
                    status, url = http_error[0]
                    self.logger.error(f"  HTTP {status} sur {url}")
                    return None
                time.sleep(0.5)

            self.logger.error(f"  Timeout download {label} ({timeout}s)")
            return None
        finally:
            self.page.remove_listener("download", on_download)
            self.page.remove_listener("response", on_response)

    def _fetch_download(self, url, target_path, label, post_data=None, final=True):
        """Téléchargement via requête HTTP directe (fetch() dans la page).

        Utilise les cookies du navigateur pour faire une requête directe, sans
        dépendre de la page courante (évite les problèmes de navigation et
        l'event download capricieux sur Mac).

        Args:
            url: URL complète du download (form action)
            target_path: Path du fichier de sortie
            label: Label pour les logs
            post_data: dict des champs de formulaire → requête POST
                       (application/x-www-form-urlencoded). None → GET.
            final: False pour un essai qui sera retenté — son échec est logué
                   en ⚠ et non en ❌ : l'orchestrateur compte chaque ❌ comme
                   une étape en échec (`cpt_fetch.py`), même rattrapée ensuite.

        Returns:
            True si succès, False sinon
        """
        try:
            # fetch() exécuté DANS la page, pas context.request : ce dernier
            # porte les cookies mais pas l'empreinte du navigateur, et
            # BoursoBank y voit une 2ᵉ session — redirection
            # /connexion/?ubiquite= et session coupée (12/11/2026, 2 runs).
            res = self.page.evaluate(
                """async ([url, form]) => {
                    const init = {credentials: 'include'};
                    if (form) {
                        init.method = 'POST';
                        init.body = new URLSearchParams(form);
                    }
                    const r = await fetch(url, init);
                    const bytes = new Uint8Array(await r.arrayBuffer());
                    let bin = '';
                    for (let i = 0; i < bytes.length; i += 0x8000)
                        bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
                    return {status: r.status, ok: r.ok, url: r.url,
                            ctype: r.headers.get('content-type') || '',
                            body: btoa(bin)};
                }""",
                [url, post_data],
            )
            method = 'POST' if post_data is not None else 'GET'
            self.logger.info(f"  Requête directe {label} ({method}): HTTP {res['status']}")

            if not res['ok']:
                log = self.logger.error if final else self.logger.warning
                log(f"  HTTP {res['status']} sur {res['url']}")
                return False

            body = base64.b64decode(res['body'])

            # Garde-fou : BoursoBank renvoie parfois HTTP 200 avec une page HTML
            # (session expirée, mauvaise URL de formulaire) au lieu du CSV. On
            # refuse d'enregistrer ce contenu — sinon le format échoue plus tard
            # sur un cryptique KeyError 'dateOp'.
            ctype = res['ctype'].lower()
            if 'text/html' in ctype or self.looks_like_html(body):
                self.logger.error(
                    f"  Réponse HTML (pas un CSV) sur {res['url']} — "
                    "session expirée ou mauvais formulaire d'export ?")
                return False

            target_path.parent.mkdir(parents=True, exist_ok=True)
            with open(target_path, 'wb') as f:
                f.write(body)

            self.logger.info(f"  {target_path.name} (direct)")
            self.downloads.append(target_path)
            return True

        except Exception as e:
            self.logger.error(f"  Requête directe {label}: {e}")
            return False

    def export_account_operations(self, account_name, account_url):
        """Export CSV des opérations d'un compte bancaire.

        Args:
            account_name: nom du fichier de sortie (ex: "compte_principal")
            account_url: URL de la page de détails du compte

        Returns:
            True si succès
        """
        try:
            self.logger.info(f"Export {account_name}")

            self.page.goto(account_url, wait_until="domcontentloaded", timeout=30000)
            time.sleep(2)

            # Cliquer sur "Exporter mes opérations"
            export_link = self.page.locator("a:has-text('Exporter')")
            export_link.first.wait_for(state="visible", timeout=TIMEOUT_PAGE)
            export_link.first.click()
            time.sleep(2)

            # Attendre que le formulaire JS soit chargé
            self.page.locator("#movementSearch_fromDate").wait_for(
                state="visible", timeout=TIMEOUT_PAGE
            )
            time.sleep(1)

            # Remplir les dates via JavaScript
            start_date, end_date = get_date_range()

            self.page.evaluate("""
                ([startDate, endDate]) => {
                    const fromField = document.getElementById('movementSearch_fromDate');
                    fromField.value = startDate;
                    fromField.dispatchEvent(new Event('input', { bubbles: true }));
                    fromField.dispatchEvent(new Event('change', { bubbles: true }));

                    const toField = document.getElementById('movementSearch_toDate');
                    toField.value = endDate;
                    toField.dispatchEvent(new Event('input', { bubbles: true }));
                    toField.dispatchEvent(new Event('change', { bubbles: true }));
                }
            """, [start_date, end_date])

            time.sleep(0.5)

            # Sélectionner format CSV
            csv_radio = self.page.locator("input[value='CSV']")
            if not csv_radio.is_checked():
                csv_radio.click(force=True)

            target_name = f"export_{account_name}.csv"
            target_path = self.dropbox_dir / target_name

            # Export par soumission RÉELLE du formulaire (#movementSearch_submit)
            # + capture du download, sur TOUS les OS (s.205). BoursoBank a basculé
            # l'export des comptes en POST/redirect : l'ancien chemin Mac (requête
            # HTTP directe _export_http) retombe désormais sur du HTML → garde-fou
            # → échec (compte_principal/livret restaient bloqués). La soumission
            # navigateur sert le CSV (Content-Disposition: attachment) ET gère le
            # cas « compte vide » (bandeau « Aucune opération »). BB tournant
            # headed sur Mac, l'event download s'y déclenche normalement.
            # NB : export_titres_complete garde son HTTP direct (endpoints titres
            # non migrés, toujours fonctionnels).
            ok = self._export_browser_download(target_path, account_name)

            if not ok:
                self._dump_page_debug(f'download_fail_{account_name}', force=True)
                return False

            self.logger.info(f"  {target_name} ({start_date} → {end_date})")
            return True

        except Exception as e:
            self.logger.error(f"Erreur export {account_name}: {e}")
            self._dump_page_debug(f'download_fail_{account_name}', force=True)
            return False

    def _export_browser_download(self, target_path, account_name):
        """[Linux] Soumet le formulaire d'export via le navigateur et sauve le
        download capturé. Seul chemin fiable : BoursoBank ne sert le CSV qu'à une
        vraie soumission du form (POST) ; une requête HTTP retombe sur du HTML.

        Gère le cas « compte vide » : si BoursoBank affiche le bandeau « Aucune
        opération ne correspond à vos filtres de recherche », aucun fichier n'est
        généré — c'est un succès légitime (rien à exporter), pas un timeout/échec.
        """
        submit_btn = self.page.locator("#movementSearch_submit")
        if submit_btn.count() == 0:
            self.logger.error("  Bouton submit export (#movementSearch_submit) introuvable")
            return False

        empty_banner = self.page.locator("text=Aucune opération ne correspond")

        download_obj = [None]

        def on_download(dl):
            download_obj[0] = dl

        self.page.on("download", on_download)
        try:
            submit_btn.click(force=True)
            deadline = time.time() + 60
            while time.time() < deadline:
                if download_obj[0]:
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    download_obj[0].save_as(str(target_path))
                    # BoursoBank sert parfois une page HTML (login/redirect) en
                    # guise de « download » quand la session a expiré → refuser,
                    # sinon le format planterait sur KeyError 'dateOp'.
                    if not self.reject_saved_if_html(target_path, account_name):
                        return False
                    self.downloads.append(target_path)
                    return True
                if empty_banner.count() > 0 and empty_banner.first.is_visible():
                    self.logger.info(
                        f"  Aucune opération sur la période pour {account_name} "
                        "— rien à exporter (compte sans mouvement)")
                    return True
                time.sleep(0.5)
            self.logger.error(f"  Timeout download {account_name} (60s)")
            return False
        finally:
            self.page.remove_listener("download", on_download)

    def export_titres_complete(self):
        """Export positions + mouvements titres en une seule visite.

        1. Navigate to Portefeuille titres
        2. Impression PDF portefeuille (solde Espèces pour Réserve)
        3. Export positions CSV
        4. Basculer sur onglet Mouvements
        5. Export 6 mois de mouvements

        Returns:
            True si succès
        """
        try:
            self.logger.info("Export positions + mouvements titres")

            # Aller sur la page accueil puis Portefeuille titres
            self.page.goto(f"{self.base_url}/", wait_until="domcontentloaded", timeout=30000)
            time.sleep(2)

            titres_link = self.page.locator("a:has-text('Portefeuille titres')")
            titres_link.first.wait_for(state="visible", timeout=TIMEOUT_PAGE)
            titres_link.first.click()
            time.sleep(3)

            # ÉTAPE 1 : PDF portefeuille (solde Espèces pour Réserve)
            self.save_page_as_pdf("Portefeuille - BoursoBank.pdf")

            # ÉTAPE 2 : Export positions CSV
            # Requête HTTP directe (cf. mouvements titres) plutôt que
            # _click_and_download : sur Mac Chromium, l'event download
            # ne se déclenche pas pour ce lien (timeout 30s observé).
            try:
                csv_link = self.page.locator("a:has-text('Exporter en CSV')")
                csv_link.first.wait_for(state="visible", timeout=TIMEOUT_PAGE)

                csv_href = csv_link.first.get_attribute('href')
                if not csv_href:
                    self.logger.warning("  Lien Exporter en CSV positions sans href")
                    self._dump_page_debug('download_fail_positions', force=True)
                else:
                    if csv_href.startswith('/'):
                        csv_href = self.base_url + csv_href
                    target_name = f"export-positions-instantanees-{datetime.now():%Y%m%d}.csv"
                    target_path = self.dropbox_dir / target_name
                    if not self._fetch_download(csv_href, target_path, 'positions'):
                        self._dump_page_debug('download_fail_positions', force=True)
            except Exception as e:
                self.logger.warning(f"  Export positions CSV: {e}")
                self._dump_page_debug('download_fail_positions', force=True)

            # ÉTAPE 3 : Basculer sur onglet Mouvements
            mouvements_tab = self.page.locator("a:has-text('Mouvements')")
            mouvements_tab.first.wait_for(state="visible", timeout=TIMEOUT_PAGE)
            mouvements_tab.first.click()
            time.sleep(2)

            # ÉTAPE 4 : Export mouvements (6 mois)
            self.logger.info("  Export mouvements (6 mois)")

            # Le select natif est masqué par un custom dropdown CSS
            self.page.locator("#form_period").wait_for(state="attached", timeout=TIMEOUT_PAGE)

            # Extraire les valeurs des options AVANT la boucle
            months_data = self.page.evaluate("""
                () => {
                    const select = document.getElementById('form_period');
                    const options = Array.from(select.options);
                    // Options 1 à 6 = les 6 derniers mois
                    return options.slice(1, 7).map(o => ({
                        value: o.value,
                        text: o.text
                    }));
                }
            """)

            for month_info in months_data:
                month_value = month_info['value']
                month_text = month_info['text']
                self.logger.info(f"    {month_text}")

                # Sélectionner le mois et soumettre
                self.page.evaluate("""
                    ([value]) => {
                        const select = document.getElementById('form_period');
                        select.value = value;
                        select.dispatchEvent(new Event('change', { bubbles: true }));
                    }
                """, [month_value])
                time.sleep(0.5)

                self.page.locator("#form_submit").click(force=True)
                time.sleep(2)  # Attendre rechargement complet

                # Mois sans mouvement : BB n'affiche pas de lien d'export
                # (Novembre, 12/11/2026). Libellé exact non capturé — la
                # capture « titres_mois_sans_lien » ci-dessous le donnera.
                empty = self.page.locator(
                    "text=/Aucune? (opération|mouvement)/i").first
                try:
                    no_link = self.page.locator(
                        "a:has-text('Exporter en CSV')").count() == 0
                    if no_link and empty.is_visible(timeout=1000):
                        self.logger.info(
                            f"      Aucun mouvement en {month_text} — rien à exporter")
                        continue
                except Exception:
                    pass

                # Télécharger CSV si disponible (retry avec re-fetch du href si 401)
                downloaded = False
                for attempt in range(1, 4):
                    try:
                        csv_link = self.page.locator("a:has-text('Exporter en CSV')")
                        csv_link.first.wait_for(state="visible", timeout=5000)

                        # Extraire le href (frais à chaque tentative — token peut expirer)
                        csv_href = csv_link.first.get_attribute('href')
                        if not csv_href:
                            self.logger.info(f"      Pas de lien CSV")
                            break
                        if csv_href.startswith('/'):
                            csv_href = self.base_url + csv_href
                        target_name = f"export-operations-{month_value}.csv"
                        target_path = self.dropbox_dir / target_name
                        if self._fetch_download(csv_href, target_path, f'mouvements_{month_text}',
                                                final=(attempt == 3)):
                            self.logger.info(f"      Export CSV: {target_name}")
                            downloaded = True
                            break
                        # Échec : retry après pause
                        if attempt < 3:
                            self.logger.info(f"      Retry {attempt + 1}/3 dans 2s...")
                            time.sleep(2)
                            # Re-soumettre pour rafraîchir le token
                            self.page.locator("#form_submit").click(force=True)
                            time.sleep(2)
                    except Exception as e:
                        self.logger.info(f"      Tentative {attempt}/3 échouée: {e}")
                        if attempt < 3:
                            time.sleep(2)
                if not downloaded:
                    # ❌ : un mois manquant est une étape en échec (verdict ⚠ de cpt_fetch)
                    self.logger.error(f"      Échec téléchargement {month_text} après 3 tentatives")
                    self._dump_page_debug('titres_mois_sans_lien', force=True)

            self.logger.info("  Mouvements titres collectés")
            return True

        except Exception as e:
            self.logger.error(f"Erreur export titres: {e}")
            self._dump_page_debug('download_fail_titres', force=True)
            return False

    def print_accueil_pdf(self):
        """Imprime la page d'accueil (soldes de tous les comptes) en PDF.

        Returns:
            Path du fichier PDF ou None
        """
        self.logger.info("Impression page accueil (soldes)")

        try:
            self.page.goto(f"{self.base_url}/", wait_until="domcontentloaded", timeout=30000)
            time.sleep(2)

            # Attendre que les soldes soient chargés.
            # Timeout court (5s) : non-bloquant — save_page_as_pdf produit
            # un PDF correct même sans (cf. journal 2026-05-18). Le sélecteur
            # .c-card-account n'est plus toujours visible côté BoursoBank.
            try:
                self.page.locator(".c-card-account").first.wait_for(
                    state="visible", timeout=5000
                )
            except Exception:
                self.logger.warning("Timeout chargement page accueil (non-bloquant)")

            return self.save_page_as_pdf("Mes Comptes - BoursoBank.pdf")

        except Exception as e:
            self.logger.error(f"  Erreur impression PDF accueil: {e}")
            return None

    def check_downloaded_files(self):
        """Vérifie et renomme les fichiers téléchargés.

        Identification par contenu (numéro de compte dans la première ligne).
        Les numéros et noms de fichiers sont dérivés de config_accounts.json.
        """
        # Mapping numéro → nom de fichier de sortie
        _EXPORT_NAMES = {
            'Compte chèque BB': 'export_compte_principal.csv',
            'Compte livret BB': 'export_livret_bourso.csv',
        }

        # Collecter tous les fichiers à analyser
        export_ops_files = list(self.dropbox_dir.glob('export-operations-*.csv'))
        for name in ['export.csv', 'export (1).csv']:
            f = self.dropbox_dir / name
            if f.exists():
                export_ops_files.append(f)
        export_ops_files = sorted(export_ops_files)

        identified = {}  # numero → csv_file
        mouvements_titres = []

        for csv_file in export_ops_files:
            try:
                with open(csv_file, 'r', encoding='utf-8-sig') as f:
                    header = f.readline().strip().replace('"', '')
                    first_line = f.readline().strip().replace('"', '')

                if 'dateOp;dateVal;label' in header and 'accountNum' in header:
                    for numero in _BB_ACCOUNTS:
                        if numero in first_line:
                            identified[numero] = csv_file
                            break
                elif 'Date opération' in header and 'Code ISIN' in header:
                    mouvements_titres.append(csv_file)
            except Exception as e:
                self.logger.debug(f"Erreur analyse {csv_file.name}: {e}")

        # Renommer les fichiers identifiés
        for numero, csv_file in identified.items():
            account_name = _BB_ACCOUNTS[numero]
            export_name = _EXPORT_NAMES.get(account_name)
            if export_name:
                new_path = self.dropbox_dir / export_name
                if new_path.exists():
                    new_path.unlink()
                csv_file.rename(new_path)
                self.logger.info(f"{csv_file.name} → {export_name}")

        if mouvements_titres:
            self.logger.info(f"{len(mouvements_titres)} fichier(s) mouvements titres")

        # Fichiers positions
        export_pos = list(self.dropbox_dir.glob('export-positions-instantanees-*.csv'))
        if export_pos:
            self.logger.info(f"{len(export_pos)} fichier(s) positions titres")

        # PDF soldes
        pdf_files = list(self.dropbox_dir.glob('*.pdf'))
        for pdf in pdf_files:
            self.logger.info(f"{pdf.name} (soldes)")


    def run(self):
        """Workflow principal : login, export comptes, titres, PDF."""
        # Credentials
        username, password = self.load_gpg_credentials()
        if not username or not password:
            self.logger.error("Credentials invalides ou incomplets")
            return False

        # Connexion
        self.step("Login")
        if not self.wait_for_login(username, password):
            self.logger.error("Échec connexion")
            return False

        # Collecte des données (3 sources gatantes : compte, livret, titres ;
        # le PDF accueil/soldes est non-fatal — cf. plus bas, #158)
        success_count = 0
        total_count = 3

        # Extraire les URLs des comptes depuis la page accueil
        self.step("Opérations")
        self.page.goto(f"{self.base_url}/", wait_until="domcontentloaded", timeout=30000)
        time.sleep(3)

        # Extraire les liens de comptes réels (URLs avec hash 32 chars)
        account_links = self.page.evaluate("""
            () => {
                const links = document.querySelectorAll('a[href]');
                const accounts = [];
                // Pattern : /compte/<type>/[.../<subtype>/]<hash-32-chars>/
                const hashPattern = /\\/compte\\/(?:\\w+\\/)+[a-f0-9]{32}\\//;
                for (const link of links) {
                    const href = link.getAttribute('href');
                    const text = link.textContent.trim().replace(/\\s+/g, ' ');
                    if (href && hashPattern.test(href)) {
                        accounts.push({href, text: text.substring(0, 80)});
                    }
                }
                return accounts;
            }
        """)

        self.logger.verbose(f"Liens comptes trouvés: {len(account_links)}")
        for a in account_links:
            self.logger.verbose(f"  {a['text']} → {a['href']}")

        # Identifier les comptes par type d'URL
        compte_url = None
        livret_url = None
        for a in account_links:
            href = a['href']
            if href.startswith('/'):
                href = self.base_url + href
            if not compte_url and '/compte/cav/' in href:
                compte_url = href
            if not livret_url and ('/compte/epargne/' in href or '/csl/' in href):
                livret_url = href

        # Compte principal
        if compte_url:
            self.logger.info(f"  Compte principal: {compte_url}")
            if self.export_account_operations("compte_principal", compte_url):
                success_count += 1
        else:
            self.logger.warning("Compte principal non trouvé sur le dashboard")

        # Livret Bourso+
        if livret_url:
            self.logger.info(f"  Livret: {livret_url}")
            if self.export_account_operations("livret_bourso", livret_url):
                success_count += 1
        else:
            self.logger.warning("Livret Bourso+ non trouvé sur le dashboard")

        # Portefeuille titres complet (positions + mouvements)
        self.step("Soldes")
        if self.export_titres_complete():
            success_count += 1

        # PDF page accueil (soldes) — NON-FATAL (#158) : les soldes sont
        # recalculés à l'import et une alerte se déclenche si l'écart est
        # notable. Un accueil manqué ne doit pas faire échouer BB (≠ les 3
        # sources d'opérations). On le tente, on log si absent, sans gater.
        if not self.print_accueil_pdf():
            self.logger.warning("PDF accueil (soldes) manquant (non-bloquant : recalculé + alerte import)")

        # Vérifier les fichiers téléchargés
        time.sleep(2)
        self.check_downloaded_files()

        # Résumé
        total_files = len(self.downloads)
        if success_count < total_count:
            self.logger.warning(f"Collecte partielle: {success_count}/{total_count} sources, {total_files} fichier(s)")
        else:
            self.logger.info(f"Collecte terminée: {success_count}/{total_count} sources, {total_files} fichier(s)")
        self.logger.info(f"Fichiers dans: {self.dropbox_dir}")

        return success_count == total_count


if __name__ == '__main__':
    sys.exit(fetch_main(BbFetcher, description='Fetch données BoursoBank via Playwright'))

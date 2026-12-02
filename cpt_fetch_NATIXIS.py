#!/usr/bin/env python3
"""
cpt_fetch_NATIXIS.py - Récupération automatique des données PEE (Plan d'Épargne Entreprise)
Collecte les valorisations et opérations depuis l'espace Inter Épargne via impression PDF.

Prérequis:
- pip install playwright
- playwright install chrome

Usage:
  ./cpt_fetch_NATIXIS.py           # Mode normal
  ./cpt_fetch_NATIXIS.py -v        # Mode verbeux

Fichiers générés:
  - dropbox/NATIXIS/Mon épargne en détail - Natixis Interépargne.pdf
  - dropbox/NATIXIS/Historique et suivi de mes opérations - Natixis Interépargne.pdf
  - dropbox/NATIXIS/Arbitrage AAAA-MM-JJ - Natixis Interépargne.pdf (un par arbitrage récent)
"""

import re
import sys
import time
from datetime import datetime, timedelta

from inc_fetch import BaseFetcher, fetch_main, config

# URLs directes
URL_POSITIONS = "https://hsbc.epargnants.votreepargnesalariale.com/front/saving-detail"
URL_OPERATIONS = "https://hsbc.epargnants.votreepargnesalariale.com/front/transactions"

TIMEOUT_PAGE = 15000  # ms
LOGIN_2FA_TIMEOUT = 180000  # ms — fin du login, 2FA SMS humaine comprise
# Arbitrages dont on imprime le détail (fonds source → fonds cibles) : même fenêtre
# que le filtrage à l'import, au-delà le détail serait écarté de toute façon.
ARBITRAGE_JOURS = config.getint('NATIXIS', 'max_days_back',
                                fallback=config.getint('general', 'max_days_back', fallback=91))


# ============================================================================
# DESCRIPTION (consommée par la GUI onglet Sites)
# ============================================================================

DESCRIPTION = """Plan Épargne Entreprise — compte-titre unique.

══════ Configuration ══════

Compte unique.

══════ 2FA ══════

Code SMS à chaque connexion (depuis 10/2026) : choisir « SMS », saisir le code.

══════ Collecte manuelle de secours ══════

1. Opérations + Solde
   hsbc.epargnants.votreepargnesalariale.com → Historique
   → Imprimer (Ctrl+P) → garder le nom PDF

2. Positions
   → Épargne en détail → Imprimer (Ctrl+P) → garder le nom PDF
   → dropbox/NATIXIS/

3. Arbitrages (facultatif)
   Historique → clic sur la ligne « Modification de placements »
   → Imprimer → « Arbitrage AAAA-MM-JJ - Natixis Interépargne.pdf"""


class PeeFetcher(BaseFetcher):
    def __init__(self, verbose=False):
        super().__init__(caller_file=__file__, verbose=verbose,
                         viewport={"width": 1400, "height": 1000})

    def run(self):
        """Logique métier : login + impression 2 PDFs."""
        self.step("Login")
        if not self.wait_for_login():
            self.logger.error("Échec de connexion")
            return False

        failed = []

        self.step("Soldes")
        pdf_positions = self.print_page_pdf(
            URL_POSITIONS,
            "Mon épargne en détail - Natixis Interépargne.pdf",
            "positions"
        )
        if not pdf_positions:
            # Non-bloquant : les soldes sont recalculés à l'import et une
            # alerte se déclenche si l'écart est notable. Un PDF positions
            # manqué ne doit pas faire échouer la collecte (≠ Opérations).
            self.logger.warning("PDF positions manquant (non-bloquant : recalculé + alerte import)")

        self.step("Opérations")
        pdf_operations = self.print_page_pdf(
            URL_OPERATIONS,
            "Historique et suivi de mes opérations - Natixis Interépargne.pdf",
            "opérations"
        )
        if not pdf_operations:
            failed.append("PDF opérations")
        else:
            self.step("Arbitrages")
            self.print_arbitrages()

        total = len(self.downloads)
        if failed:
            self.logger.warning(f"Collecte partielle: {total} PDF, échecs: {', '.join(failed)}")
        elif total:
            self.logger.info(f"Collecte {self.site_name} terminée ({total} PDF)")
        else:
            self.logger.warning("Aucun fichier créé")

        return not failed

    def wait_for_login(self):
        """Navigue vers le dashboard et gère le login si nécessaire.

        Returns:
            True si connecté, False sinon
        """
        self.logger.info("Vérification session...")
        self.page.goto(self.base_url, wait_until="networkidle", timeout=30000)

        # Attendre qu'Angular rende soit le formulaire login soit le dashboard
        login_field = self.page.locator("input[data-testid='login-form-input']")
        try:
            login_field.wait_for(state="visible", timeout=5000)
        except Exception:
            # Pas de formulaire login après 5s : session active… ou page de
            # maintenance, qui n'a pas de formulaire non plus.
            if self._en_maintenance():
                return False
            self.logger.info("Session active (profil Chrome)")
            return True

        # Login requis
        self.logger.info("Connexion requise...")
        login_id, password = self.load_gpg_credentials()
        if not login_id or not password:
            self.logger.error("Credentials non trouvés")
            return False

        return self._fill_login(login_id, password)

    def _fill_login(self, login_id, password):
        """Remplit le formulaire de login.

        Returns:
            True si login réussi, False sinon
        """
        try:
            self._dismiss_cookies()
            self._select_french()

            # Saisir le login
            self.logger.info("Saisie du login...")
            login_field = self.page.locator("input[data-testid='login-form-input']")
            login_field.wait_for(state="visible", timeout=TIMEOUT_PAGE)
            login_field.fill(login_id)

            # Bouton "Je valide"
            validate_btn = self.page.locator("nie-button[data-testid='validate-button'] button")
            validate_btn.wait_for(state="visible", timeout=5000)
            # Attendre que le bouton ne soit plus disabled
            self.page.wait_for_function(
                "() => !document.querySelector(\"nie-button[data-testid='validate-button'] button[disabled]\")",
                timeout=5000
            )
            validate_btn.click()
            self.logger.info("Login validé")

            # Clavier virtuel pour le mot de passe
            self.logger.info("Saisie du mot de passe...")
            if not self._click_virtual_keyboard(password):
                return False

            # Bouton "Suivant"
            next_btn = self.page.locator("//span[contains(text(), 'Suivant') or contains(text(), 'Next')]")
            next_btn.wait_for(state="visible", timeout=TIMEOUT_PAGE)
            next_btn.click()
            self.logger.info("Mot de passe validé")

            # Interstitiel post-login "Simplifiez vos prochaines connexions /
            # Enregistrer un appareil de confiance" (Natixis 2026) : cliquer
            # "Plus tard" pour NE PAS enrôler l'appareil et poursuivre. Sinon la
            # page reste sur l'IdP SAML (/auth) et la détection de connexion
            # ci-dessous timeoute. Best-effort — absent si déjà écarté.
            self._dismiss_trusted_device_interstitial()

            # 2FA SMS (Natixis, depuis 10/2026) : choix du mode puis code à 6
            # chiffres, saisis par l'humain. 30 s ne suffisaient pas (SMS + saisie).
            try:
                self.page.locator("text=Sélectionnez un mode d").first.wait_for(
                    state="visible", timeout=8000)
                self.logger.alert("VALIDATION 2FA — Choisis « SMS » puis saisis le code dans Chrome")
            except Exception:
                pass  # pas d'écran 2FA (session de confiance) : on poursuit

            # Vérifier connexion réussie : attendre une URL stable hors du flux login
            try:
                self.page.wait_for_function(
                    "() => !window.location.href.includes('/login') "
                    "&& !window.location.href.includes('/auth') "
                    "&& document.readyState === 'complete'",
                    timeout=LOGIN_2FA_TIMEOUT
                )
                self.logger.info(f"Connexion réussie — title='{self.page.title()}' url='{self.page.url}'")
                return True
            except Exception as e:
                # Diagnostic : afficher l'état actuel
                try:
                    cur_title = self.page.title()
                    cur_url = self.page.url
                    self.logger.error(f"Timeout connexion : title='{cur_title}' url='{cur_url}'")
                except Exception:
                    pass
                # DIAG à chaud : capturer ce que Natixis affiche après "Suivant"
                # (mauvais mdp ? étape ajoutée ? confirmation ?).
                self._dump_page_debug('login_timeout', force=True)
                raise

        except Exception as e:
            self.logger.error(f"Erreur connexion: {e}")
            return False

    def _dismiss_trusted_device_interstitial(self):
        """Écarte l'assistant post-login "Simplifiez vos prochaines connexions /
        Enregistrer un appareil de confiance" (Natixis 2026), en 2 écrans :
        1) "Plus tard" (ne PAS enrôler l'appareil) ;
        2) cocher "Ne plus proposer ce message" (le profil persistant sautera
           l'assistant aux prochains runs) puis "Continuer".
        Best-effort : chaque étape est absente si l'assistant est déjà écarté."""
        # Écran 1 : "Plus tard" (vs "Continuer" = enrôler l'appareil)
        try:
            plus_tard = self.page.locator(
                "//button[contains(., 'Plus tard') or contains(., 'Later')]"
            )
            plus_tard.first.wait_for(state="visible", timeout=8000)
            plus_tard.first.click()
            self.logger.info("Assistant appareil de confiance : 'Plus tard'")
            time.sleep(1)
        except Exception:
            return  # assistant absent → rien à faire

        # Écran 2 : cocher "ne plus proposer" (best-effort) + "Continuer"
        try:
            checkbox = self.page.locator("input[type='checkbox']")
            if checkbox.count() > 0 and checkbox.first.is_visible(timeout=2000):
                checkbox.first.check()
        except Exception:
            pass
        try:
            continuer = self.page.locator(
                "//button[contains(., 'Continuer') or contains(., 'Continue')]"
            )
            continuer.first.wait_for(state="visible", timeout=5000)
            continuer.first.click()
            self.logger.info("Assistant appareil de confiance écarté (Continuer)")
            time.sleep(1)
        except Exception:
            pass

    def _dismiss_cookies(self):
        """Accepte le popup cookies si présent."""
        try:
            cookie_btn = self.page.locator(
                "//button[contains(text(), 'Tout accepter') or contains(text(), 'Accept all')]"
            )
            cookie_btn.first.click(timeout=3000)
            self.logger.info("Cookies acceptés")
        except Exception:
            pass

    def _select_french(self):
        """Sélectionne la langue française via le mat-select Angular."""
        try:
            lang_select = self.page.locator("#select-language")
            lang_select.wait_for(state="visible", timeout=10000)
            lang_select.click()
            time.sleep(0.3)

            french_option = self.page.locator("//mat-option[contains(., 'Français')]")
            french_option.wait_for(state="visible", timeout=5000)
            french_option.click(force=True)
            self.logger.info("Langue française sélectionnée")
            time.sleep(0.5)
        except Exception as e:
            self.logger.warning(f"Langue non sélectionnée: {e}")

    def _click_virtual_keyboard(self, password):
        """Clique sur le clavier virtuel PEE (chiffres dans le HTML, pas d'OCR).

        Returns:
            True si succès, False sinon
        """
        try:
            keyboard = self.page.locator("app-login-password-keyboard")
            keyboard.wait_for(state="visible", timeout=TIMEOUT_PAGE)

            buttons = keyboard.locator("app-login-password-keyboard-input button")
            count = buttons.count()
            self.logger.verbose(f"{count} boutons détectés")

            # Mapper chaque bouton à son chiffre
            button_map = {}
            for i in range(count):
                btn = buttons.nth(i)
                digit_span = btn.locator("span.text-primary-600")
                if digit_span.count() > 0:
                    digit = digit_span.text_content().strip()
                    if digit.isdigit():
                        button_map[digit] = btn

            if not button_map:
                self.logger.error("Aucun chiffre détecté sur le clavier")
                return False

            self.logger.verbose(f"Clavier déchiffré: {len(button_map)} chiffres")

            # Cliquer sur chaque chiffre du mot de passe
            for char in password:
                if char not in button_map:
                    self.logger.error(f"Chiffre '{char}' non trouvé sur le clavier")
                    return False
                button_map[char].click()
                time.sleep(0.1)

            self.logger.info("Mot de passe saisi")
            return True

        except Exception as e:
            self.logger.error(f"Erreur clavier virtuel: {e}")
            return False

    def _en_maintenance(self):
        """Vrai si la page affichée est l'avis « Site en maintenance » ; le journalise.

        Le 12/11/2026, cet avis a passé pour une session active et a été
        imprimé à la place des deux relevés (collecte ✓, PDF vides de données).
        """
        avis = self.page.locator("text=/site en maintenance/i")
        try:
            if not avis.first.is_visible():
                return False
        except Exception:
            return False
        try:
            texte = " ".join(self.page.locator("body").inner_text(timeout=2000).split())
        except Exception:
            texte = "Site en maintenance"
        self.logger.error(f"Site Natixis en maintenance : {texte[:200]}")
        return True

    def print_arbitrages(self):
        """Imprime le détail de chaque arbitrage réalisé récent.

        La liste de l'historique ne donne que le fonds source ; la répartition
        (« Depuis le » / « Vers le ») n'apparaît qu'au clic sur la ligne, à URL
        inchangée — d'où le clic puis le rechargement de la liste. Non bloquant :
        sans détail, le formatage garde la ligne à 0 et l'avertit.
        """
        limite = datetime.now() - timedelta(days=ARBITRAGE_JOURS)
        lignes = self._lignes_arbitrage()
        dates = []
        for texte in lignes:
            m = re.search(r'(\d{2}/\d{2}/\d{4})', texte)
            if not m or 'Réalisée' not in texte:
                continue  # « Enregistrée » : demande en cours, pas encore exécutée
            d = datetime.strptime(m.group(1), '%d/%m/%Y')
            if d >= limite:
                dates.append(m.group(1))
        if not dates:
            self.logger.info(f"Aucun arbitrage réalisé depuis {ARBITRAGE_JOURS} jours")
            return

        vus = {}
        for date_str in dates:
            rang = vus.get(date_str, 0)  # 2 arbitrages le même jour : n-ième ligne
            vus[date_str] = rang + 1
            nom_date = datetime.strptime(date_str, '%d/%m/%Y').strftime('%Y-%m-%d')
            suffixe = f" ({rang + 1})" if rang else ""
            filename = f"Arbitrage {nom_date}{suffixe} - Natixis Interépargne.pdf"
            try:
                self.page.goto(URL_OPERATIONS, wait_until="networkidle", timeout=30000)
                self.page.locator("app-root").wait_for(state="attached", timeout=TIMEOUT_PAGE)
                ligne = self._localiser_lignes().filter(has_text=date_str).nth(rang)
                ligne.wait_for(state="visible", timeout=TIMEOUT_PAGE)
                ligne.click()
                self.page.get_by_text("Vers le").first.wait_for(state="visible", timeout=TIMEOUT_PAGE)
                time.sleep(1)
                if not self.save_page_as_pdf(filename):
                    self.logger.warning(f"  Détail arbitrage du {date_str} non imprimé")
            except Exception as e:
                self.logger.warning(f"  Détail arbitrage du {date_str} inaccessible : {e}")
                self._dump_page_debug(f"arbitrage_{nom_date}", force=True)

    def _localiser_lignes(self):
        """Lignes du tableau de l'historique portant un arbitrage."""
        return self.page.locator("tr, [role='row']").filter(
            has_text=re.compile(r"Modification de placements"))

    def _lignes_arbitrage(self):
        """Texte de chaque ligne d'arbitrage de la liste (page déjà chargée)."""
        try:
            textes = self._localiser_lignes().all_inner_texts()
        except Exception as e:
            self.logger.warning(f"  Lignes d'arbitrage introuvables : {e}")
            textes = []
        if not textes:
            self._dump_page_debug("arbitrages_liste", force=True)
        return [" ".join(t.split()) for t in textes]

    def print_page_pdf(self, url, filename, description):
        """Navigue vers une URL et imprime la page en PDF via CDP.

        Args:
            url: URL de la page à imprimer
            filename: Nom du fichier PDF de sortie
            description: Description pour les logs

        Returns:
            Path du fichier créé ou None
        """
        self.logger.info(f"Impression {description}...")

        try:
            self.page.goto(url, wait_until="networkidle", timeout=30000)

            # Attendre le chargement Angular
            try:
                self.page.locator("app-root").wait_for(state="attached", timeout=TIMEOUT_PAGE)
                self.page.wait_for_load_state("networkidle", timeout=TIMEOUT_PAGE)
                time.sleep(2)  # Laisser Angular finir le rendu des données
            except Exception:
                self.logger.warning(f"Timeout chargement {description}")

            if self._en_maintenance():
                return None
            return self.save_page_as_pdf(filename)

        except Exception as e:
            self.logger.error(f"  Erreur impression {description}: {e}")
            return None


if __name__ == '__main__':
    sys.exit(fetch_main(PeeFetcher, description='Fetch données PEE via Playwright'))

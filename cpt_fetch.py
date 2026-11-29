#!/usr/bin/env python3
"""
Script de collecte automatique depuis plusieurs sites - Tier 1
Usage:
    cpt_fetch.py                    # Collecte depuis tous les sites actifs
    cpt_fetch.py --sites SOCGEN         # Collecte uniquement depuis SG
    cpt_fetch.py --sites SOCGEN,WISE  # Collecte depuis plusieurs sites
"""

import sys
import os
import subprocess
import argparse
import configparser
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import datetime
import inc_mode
import inc_format
from inc_logging import Logger

# ============================================================================
# CONFIGURATION
# ============================================================================

# Utiliser la détection automatique de mode avec vérification de cohérence
BASE_DIR = inc_mode.get_base_dir()
COMPTA_MODE = inc_mode.get_mode()
SCRIPT_DIR = Path(__file__).parent
CONFIG_FILE = BASE_DIR / 'config.ini'

# ── Chien de garde d'un site : DEUX budgets ─────────────────────────────────
# Un plafond unique de 300 s était INTENABLE : six fetchers déclarent
# `LOGIN_TIMEOUT_S = 300`, soit exactement le budget du processus entier. Un
# site qui consommait vraiment sa fenêtre de login était tué par son parent
# AVANT d'avoir commencé son travail — et tué net (`kill`), donc sans erreur,
# sans dump, et sans une ligne au journal. eToro y est passé trois fois le
# 10/09/2026.
# Le parent ne doit JAMAIS devancer le fetcher : celui-ci a son propre timeout,
# qui produit une erreur propre et un dump. Le chien de garde est là pour
# rattraper un processus VRAIMENT bloqué, pas pour arbitrer une attente.
# Demandes d'annulation déposées par la GUI : un fichier par site, que le
# surveillant du site concerné consomme. La GUI ne détient que le PID de
# l'orchestrateur — passer par un fichier lui évite de tuer un petit-fils
# par-dessus son parent : l'orchestrateur reste PROPRIÉTAIRE de ses processus,
# et l'échec emprunte son chemin normal (statistiques, journal, compte rendu).
ANNULATIONS = BASE_DIR / 'logs' / 'cancel'
# `pre_fetch_cmd` d'un site (cf. fetch_site) : préparer une source n'est pas
#   collecter ; au-delà, elle est tenue pour indisponible.
PRE_FETCH_TIMEOUT = 60

BUDGET_MACHINE = 300   # le site travaille seul — un blocage machine meurt
                       #   toujours aussi vite qu'avant
CREDIT_HUMAIN = 360    # on attend l'humain : hors budget machine, mais BORNÉ.
                       #   Un fetcher qui oublierait son `user_done()` (cas
                       #   réel, corrigé le même jour dans cpt_fetch_ETORO)
                       #   désarmerait sinon le garde-fou pour toujours.


class ComptaFetcher:
    def __init__(self, sites_filter=None, verbose=False, auto_only=False):
        """
        Args:
            sites_filter: Liste de sites à traiter (None = tous les sites actifs)
            verbose: Mode verbeux
            auto_only: Ne collecter que le tier 'auto' (#147, mode cron)
        """
        self.sites_filter = sites_filter
        self.verbose = verbose
        self.auto_only = auto_only
        self.stats = {
            'sites_attempted': 0,
            'sites_succeeded': 0,
            'sites_failed': 0,
            'errors': [],
            'partial': [],     # étapes ❌ sous un site par ailleurs réussi (#194)
            'annules': []      # sites que TU as arrêtés — ni erreur, ni succès
        }

        # Charger la configuration
        self.config = configparser.ConfigParser()
        if not CONFIG_FILE.exists():
            print(f"❌ config.ini introuvable dans {BASE_DIR}", file=sys.stderr)
            sys.exit(1)

        self.config.read(CONFIG_FILE)
        self.debug = self.config.getboolean('general', 'DEBUG', fallback=False)

        # Créer le logger
        # ⚠ `journal_file=None` jusqu'au 10/09/2026, au motif que « les
        #   sous-scripts ont leur propre journal ». C'était l'angle mort : les
        #   sous-scripts journalisent CE QU'ILS FONT, mais le VERDICT d'un site
        #   n'est connu que du parent. Un site tué par le chien de garde ne
        #   laissait donc aucune trace — le journal s'arrêtait sur son 🔔.
        #   Même journal que les fetchers : un seul fil narratif.
        logs_dir = self.config.get('paths', 'logs', fallback='./logs')
        journal = (BASE_DIR / logs_dir / 'journal.log').resolve()
        journal.parent.mkdir(parents=True, exist_ok=True)
        self.logger = Logger(
            script_name="cpt_fetch",
            journal_file=journal,
            verbose=self.verbose,
            debug=self.debug
        )

        # Charger les sites activés
        self.enabled_sites = []
        if self.config.has_section('sites'):
            enabled = self.config.get('sites', 'enabled', fallback='')
            self.enabled_sites = [s.strip() for s in enabled.split(',') if s.strip()]

        # Filtrer si nécessaire
        if self.sites_filter:
            self.sites_to_process = [s for s in self.sites_filter if s in self.enabled_sites]
            if len(self.sites_to_process) < len(self.sites_filter):
                missing = set(self.sites_filter) - set(self.sites_to_process)
                self.logger.warning(f"Sites non configurés ou inactifs: {', '.join(missing)}")
        else:
            self.sites_to_process = self.enabled_sites

    def _verdict(self, prefix, site, ligne):
        """Verdict d'un site : sur la SORTIE (que la GUI parse pour sa table)
        ET au JOURNAL.

        Sans la seconde écriture, un verdict d'orchestrateur n'existe que dans
        la fenêtre de la GUI et disparaît avec elle. Le 10/09/2026, eToro a été
        tué trois fois par le plafond du parent : `journal.log` s'arrêtait sur
        son 🔔, sans rien après — l'échec était indiagnosticable à froid, et
        c'est ce qui m'a fait rater une erreur sur quatre en analysant le run.
        """
        print(f"{prefix}  {ligne}", flush=True)
        self.logger.journal(f"{site} : {ligne}")

    def _surveiller(self, proc, attente_humaine, prefix, site):
        """Chien de garde d'un site. True = le site s'est terminé de lui-même
        (quel que soit son code retour) ; False = il a été tué, l'échec est
        déjà journalisé. Voir BUDGET_MACHINE / CREDIT_HUMAIN en tête de module.
        """
        PAS = 1.0
        machine = humain = 0.0
        while True:
            try:
                proc.wait(timeout=PAS)
                return True                # le site a fini de lui-même
            except subprocess.TimeoutExpired:
                motif = None
                demande = ANNULATIONS / site
                if demande.exists():
                    # Consommée AVANT de tuer : si quoi que ce soit échouait
                    # ensuite, un fichier resté là annulerait le site au run
                    # suivant, sans que rien ne l'explique.
                    try:
                        demande.unlink()
                    except OSError:
                        pass
                    proc.kill()
                    proc.wait()
                    ecoule = int(round(machine + humain))
                    self._verdict(prefix, site,
                                  f"✋ ({ecoule}s) arrêté à ta demande")
                    self.stats['annules'].append(site)
                    return False
                if attente_humaine.is_set():
                    humain += PAS
                    if humain > CREDIT_HUMAIN:
                        motif = f"attente humaine > {int(CREDIT_HUMAIN // 60)} min"
                else:
                    machine += PAS
                    if machine > BUDGET_MACHINE:
                        motif = (f"bloqué > {int(BUDGET_MACHINE // 60)} min "
                                 f"sans attente humaine")
                if motif:
                    proc.kill()
                    proc.wait()
                    # Convention du fichier : `✗ (Ns) message`. La durée reste
                    # dans les parenthèses, le motif après — sinon la table de
                    # la GUI prend le motif pour une durée.
                    ecoule = int(round(machine + humain))
                    self._verdict(prefix, site,
                                  f"✗ ({ecoule}s) timeout — {motif}")
                    self.stats['errors'].append(f"{site}: timeout — {motif}")
                    return False

    def fetch_site(self, site, prefix=''):
        """Lance le script de collecte pour un site donné

        Args:
            site: Nom du site (ex: 'SOCGEN', 'WISE')
            prefix: Préfixe de ligne (ex: '[WISE] ') pour démêler la sortie
                    quand plusieurs sites collectent en parallèle (#147).

        Returns:
            bool: True si succès, False sinon
        """
        if not self.config.has_section(site):
            self.logger.error(f"Site {site}: configuration introuvable")
            return False

        site_name = self.config.get(site, 'name', fallback=site)

        # Convention automatique: cpt_fetch_SITE.py — d'abord PUB (BASE_DIR),
        # fallback PRV (BASE_DIR/custom). Permet aux sites custom
        # (sites privés sous custom/) d'être pris en charge.
        fetch_script_path = BASE_DIR / f'cpt_fetch_{site}.py'
        if not fetch_script_path.exists():
            custom_path = BASE_DIR / 'custom' / f'cpt_fetch_{site}.py'
            if custom_path.exists():
                fetch_script_path = custom_path
        if not fetch_script_path.exists():
            # Vérifier si c'est un site en mode manuel (pas de base_url)
            has_base_url = self.config.has_option(site, 'base_url')
            if not has_base_url:
                # Site en mode manuel - ignorer silencieusement
                self.logger.info(f"Site {site}: mode manuel (pas de fetch automatique)")
                return True  # Succès (pas d'erreur)
            else:
                self.logger.error(f"Site {site}: script cpt_fetch_{site}.py introuvable (ni PUB ni custom/)")
                return False

        # Toujours afficher le site en cours (ligne vide de séparation en mode
        # séquentiel ; en parallèle le préfixe suffit à démêler).
        timestamp = datetime.now().strftime('%H:%M:%S')
        if not prefix:
            print()
        print(f"{prefix}{timestamp} → {site_name} ({site})...", flush=True)
        t0 = time.monotonic()  # #150 total wall-clock du site → machine = total − Σ⏳

        # `pre_fetch_cmd` (facultatif, config.ini de la section du site) : une
        # commande qui prépare la source avant la collecte — monter, réveiller,
        # ouvrir un accès. Code non nul (ou délai dépassé) → site en ✗, sans
        # lancer le fetcher : son échec dirait moins bien la cause.
        pre_cmd = self.config.get(site, 'pre_fetch_cmd', fallback='').strip()
        if pre_cmd:
            import shlex
            argv = [os.path.expanduser(a) for a in shlex.split(pre_cmd)]
            try:
                pre = subprocess.run(argv, capture_output=True, text=True,
                                     timeout=PRE_FETCH_TIMEOUT)
                pre_ok, detail = pre.returncode == 0, (
                    (pre.stderr or pre.stdout).strip().splitlines()[-1:] or
                    [f"code retour {pre.returncode}"])[0]
            except (OSError, subprocess.TimeoutExpired) as e:
                pre_ok, detail = False, str(e)
            if not pre_ok:
                msg = f"source non prête : pre_fetch_cmd a échoué ({detail})"
                self._verdict(prefix, site,
                              f"✗ ({int(round(time.monotonic() - t0))}s) {msg}")
                self.stats['errors'].append(f"{site}: {msg}")
                return False

        try:
            # Invocation directe : laisse le shebang du script cible imposer
            # son interpréteur (notamment `python3-uno` pour cpt_fetch_quotes
            # ou tout futur fetcher UNO). Cohérent avec doctrine § Décisions
            # architecturales. Les fetchers gèrent leur flush via
            # `print(..., flush=True)` (pas besoin du -u).
            #
            # PYTHONPATH=BASE_DIR pour que les fetchers custom/ trouvent les
            # modules PUB (inc_fetch, inc_excel_schema, ...) à l'import —
            # sys.path par défaut prend le dossier du script (= custom/).
            env = {**os.environ}
            existing = env.get('PYTHONPATH', '')
            env['PYTHONPATH'] = (f"{BASE_DIR}{os.pathsep}{existing}"
                                 if existing else str(BASE_DIR))
            proc = subprocess.Popen(
                [str(fetch_script_path)],
                cwd=str(BASE_DIR),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                env=env,
            )

            output_lines = []

            # Le fil lecteur voit DÉJÀ passer les marqueurs : il sert de capteur
            # au chien de garde ci-dessous, sans rien ajouter au protocole.
            #   🔔 (alert)     → une action humaine est attendue
            #   ⏳ (user_done) → elle a été fournie
            attente_humaine = threading.Event()

            def read_output():
                for line in proc.stdout:
                    line = line.rstrip('\n')
                    output_lines.append(line)
                    if '🔔' in line:
                        attente_humaine.set()
                    elif '⏳' in line:
                        attente_humaine.clear()
                    if self.verbose:
                        print(f"{prefix}{line}", flush=True)
                    elif '🔔' in line or '⏳' in line or 'Skip' in line:
                        print(f"{prefix}  {line}", flush=True)

            reader = threading.Thread(target=read_output, daemon=True)
            reader.start()

            if not self._surveiller(proc, attente_humaine, prefix, site):
                return False

            reader.join(timeout=5)

            if proc.returncode == 0:
                # Un code retour 0 ne veut pas dire « tout est collecté » : le run()
                # des fetchers rend True dès QU'UN fichier est descendu. Une étape
                # peut donc avoir échoué sous un ✓ — vécu s.227 (eToro : « Timeout
                # téléchargement Reserve XLSX », site compté ✓ 238s, ❌ noyé au milieu
                # de 14 sites, rattrapé seulement à l'import par EXPECTED_FILES).
                # On n'a rien à demander aux fetchers : leurs lignes ❌ sont DÉJÀ dans
                # la sortie qu'on capture. Verdict nuancé ⚠ = « a produit, mais pas
                # tout » — distinct de ✗ (rien) comme de ✓ (complet). Reste un succès
                # pour le code retour : le filet dur est EXPECTED_FILES à l'import.
                elapsed = int(round(time.monotonic() - t0))
                failed_steps = [l.strip() for l in output_lines if '❌' in l]
                if failed_steps:
                    self._verdict(prefix, site,
                                  f"⚠ ({elapsed}s) {len(failed_steps)} étape(s) "
                                  f"en échec — collecte incomplète")
                    for step in failed_steps:
                        self.stats['partial'].append(f"{site}: {step}")
                else:
                    self._verdict(prefix, site, f"✓ ({elapsed}s)")
                return True
            else:
                # Chercher la dernière erreur dans la sortie capturée.
                # 1. Priorité : ligne `❌` formelle des fetchers.
                # 2. Sinon : dernière ligne d'un Traceback Python (cause typique
                #    d'erreurs non gérées : ModuleNotFoundError, etc.).
                # 3. Fallback : dernière ligne non-vide.
                last_error = ""
                for line in reversed(output_lines):
                    if '❌' in line:
                        last_error = line.strip()
                        break
                if not last_error:
                    # Détecter un traceback : prendre la ligne suivant le
                    # dernier "Traceback (most recent call last):" jusqu'à la
                    # fin (en pratique = type d'exception + message).
                    for i, line in enumerate(output_lines):
                        if 'Traceback (most recent call last)' in line:
                            tail = [l for l in output_lines[i+1:]
                                    if l.strip() and not l.startswith('  ')]
                            if tail:
                                last_error = tail[-1].strip()
                                break
                if not last_error:
                    # Dernière ligne non vide quelle qu'elle soit
                    for line in reversed(output_lines):
                        if line.strip():
                            last_error = line.strip()
                            break
                if not last_error:
                    # Sortie vraiment vide : le code retour reste le seul
                    # indice (négatif = signal, 126/127 = souci d'exécution).
                    last_error = (f"Erreur inconnue (sortie vide, "
                                  f"code retour {proc.returncode})")
                self._verdict(
                    prefix, site,
                    f"✗ ({int(round(time.monotonic() - t0))}s) {last_error}")
                self.stats['errors'].append(f"{site}: {last_error}")
                return False

        except Exception as e:
            self._verdict(prefix, site, f"✗ ({e})")
            self.stats['errors'].append(f"{site}: {e}")
            return False

    def check_gpg(self):
        """Vérifie que le fichier GPG se déchiffre (passphrase en cache ou saisie).

        Returns:
            bool: True si OK, False si échec
        """
        credentials_file = Path(self.config.get(
            'paths', 'credentials_file',
            fallback='./config_credentials.md.gpg'
        )).expanduser()

        if not credentials_file.exists():
            self.logger.error(f"Fichier credentials introuvable: {credentials_file}")
            return False

        result = subprocess.run(
            ['gpg', '--decrypt', str(credentials_file)],
            capture_output=True, text=True, check=False
        )
        if result.returncode != 0:
            self.logger.error("Échec déchiffrement GPG — abandon collecte")
            if result.stderr:
                self.logger.error(f"  {result.stderr[:200]}")
            return False
        return True

    # --- Tiérage (#147) : groupe PARALLÈLE vs groupe SÉRIEL ---------------
    # Deux axes ORTHOGONAUX. Axe A = `parallel` : le site va-t-il dans le groupe
    # parallèle (collecté en même temps que les autres) ou sériel (humain requis
    # PENDANT la collecte : 2FA/CAPTCHA/code, un à la fois) ? Axe B = `credential`
    # (dérivé de `credential_id`) ne subdivise QUE le parallèle : semi (GPG, 1
    # pinentry partagé en amont) vs auto (rien → planifiable cron).
    # → 3 tiers : auto (parallèle, sans credential) · semi (parallèle, credential)
    #   · manual (sériel).
    # `parallel` est DÉRIVÉ de la nature du fetcher (structurel, certain : un
    # fetcher sans navigateur ne sollicite jamais l'humain → parallèle),
    # SURCHARGEABLE par `[SITE] parallel` (moitié « compte » : un site navigateur
    # SANS 2FA sur ce compte → `parallel = true`).
    def _site_parallel(self, site):
        # Override config si posé ; sinon dérivé (source unique inc_format) :
        # API/RPC → parallèle, navigateur → sériel. Repli sur l'ancien nom
        # `requires_2fa` (polarité INVERSE : requires_2fa=true ⟺ parallel=false)
        # = compat transitoire, à retirer une fois les config.ini migrées.
        if self.config.has_option(site, 'parallel'):
            return self.config.getboolean(site, 'parallel')
        if self.config.has_option(site, 'requires_2fa'):
            return not self.config.getboolean(site, 'requires_2fa')
        return not inc_format.is_browser_fetcher(site, BASE_DIR)

    def _site_has_credential(self, site):
        return bool(self.config.get(site, 'credential_id', fallback='').strip())

    def _site_tier(self, site):
        if not self._site_parallel(site):
            return 'manual'
        return 'semi' if self._site_has_credential(site) else 'auto'

    def fetch_all(self):
        """Lance la collecte pour tous les sites à traiter

        Returns:
            bool: True si au moins un site a réussi, False sinon
        """
        if not self.sites_to_process:
            self.logger.error("Aucun site à traiter")
            return False

        # Tiérage (#147) : auto (ni credential ni 2FA) → semi (credential sans
        # Une demande d'annulation déposée trop tard (le site venait de finir)
        # survivrait au run et tuerait ce site au SUIVANT, sans explication.
        # On repart d'une ardoise propre.
        if ANNULATIONS.exists():
            for f in ANNULATIONS.iterdir():
                try:
                    f.unlink()
                except OSError:
                    pass

        # 2FA) → manual (2FA). Ordre stable dans chaque tier (préserve l'ordre
        # config) → l'humain n'attend pas les sites API, et ceux-ci ne bloquent
        # pas derrière un prompt 2FA.
        tier_rank = {'auto': 0, 'semi': 1, 'manual': 2}
        sites = sorted(self.sites_to_process,
                       key=lambda s: tier_rank[self._site_tier(s)])

        # Mode --auto (cron) : seul le tier 'auto' (aucun credential → aucun
        # pinentry possible → run planifiable sans humain).
        if self.auto_only:
            sites = [s for s in sites if self._site_tier(s) == 'auto']
            if not sites:
                self.logger.info("Mode --auto : aucun site du tier 'auto'")
                return True

        by_tier = {t: [s for s in sites if self._site_tier(s) == t]
                   for t in ('auto', 'semi', 'manual')}
        self.logger.verbose(
            "Tiers — auto: {} · semi: {} · manuel: {}".format(
                ', '.join(by_tier['auto']) or '—',
                ', '.join(by_tier['semi']) or '—',
                ', '.join(by_tier['manual']) or '—'))

        # GPG une seule fois, et SEULEMENT si un site en a besoin → un run --auto
        # (tier auto, sans credential) reste sans pinentry, donc planifiable.
        if any(self._site_has_credential(s) for s in sites) and not self.check_gpg():
            return False

        stats_lock = threading.Lock()

        def _run_one(site, prefix=''):
            with stats_lock:
                self.stats['sites_attempted'] += 1
            try:
                ok = self.fetch_site(site, prefix=prefix)
            except Exception as e:  # garde-fou : un site ne tue jamais le lot
                self.logger.error(f"{prefix}{site}: {e}")
                ok = False
            with stats_lock:
                self.stats['sites_succeeded' if ok else 'sites_failed'] += 1

        # Jambes CONCURRENTES (#147). Chaque non-interactif (auto+semi) = 1 jambe
        # parallèle (plafond 4). Le tier MANUEL forme UNE jambe de plus,
        # séquentielle en interne (l'humain fait une 2FA à la fois) mais tournant
        # EN MÊME TEMPS que les jambes machine → la collecte API/RPC se fait
        # PENDANT les 2FA humaines (total ≈ max, plus somme). Un seul mot de passe
        # GPG (déjà en cache) couvre tout le lot.
        non_interactive = by_tier['auto'] + by_tier['semi']
        manual = by_tier['manual']
        multi = len(non_interactive) + (1 if manual else 0) > 1
        pfx = (lambda s: f"[{s}] ") if multi else (lambda s: '')

        # Jambe manuelle : démarre tout de suite, en parallèle des jambes machine.
        manual_thread = None
        if manual:
            def _manual_leg():
                for site in manual:
                    _run_one(site, pfx(site))
            manual_thread = threading.Thread(target=_manual_leg, daemon=True)
            manual_thread.start()

        # Jambes non-interactives : parallèles, plafond 4.
        if len(non_interactive) > 1:
            self.logger.info(
                "Collecte parallèle : " + ', '.join(non_interactive)
                + (f" + séquence manuelle ({len(manual)})" if manual else ""))
            with ThreadPoolExecutor(max_workers=min(4, len(non_interactive))) as ex:
                for fut in [ex.submit(_run_one, s, pfx(s)) for s in non_interactive]:
                    fut.result()
        elif non_interactive:
            _run_one(non_interactive[0], pfx(non_interactive[0]))

        if manual_thread:
            manual_thread.join()

        return self.stats['sites_succeeded'] > 0

    def print_stats(self):
        """Affiche les statistiques de collecte"""
        if self.stats['errors']:
            print(f"\n⚠️  Erreurs ({len(self.stats['errors'])}):")
            for error in self.stats['errors']:
                print(f"  - {error}")
        # Bloc SÉPARÉ des erreurs (#194) : ces sites ont produit des fichiers, ils
        # ne sont pas en échec — mais il leur manque une source. Les mêler aux
        # erreurs brouillerait les deux notions ; les taire les rend invisibles,
        # ce qui est précisément le défaut qu'on corrige.
        # Bloc à part : tu les as arrêtés, ce ne sont ni des erreurs ni des
        # succès. Les mêler aux erreurs ferait passer une décision pour une
        # panne — même raisonnement que pour `partial` ci-dessous.
        if self.stats['annules']:
            print(f"\n✋ Arrêtés à ta demande ({len(self.stats['annules'])}) : "
                  + ', '.join(self.stats['annules']))
        if self.stats['partial']:
            print(f"\n⚠️  Collectes incomplètes ({len(self.stats['partial'])}) — "
                  f"le site a produit des fichiers, mais une étape a échoué :")
            for item in self.stats['partial']:
                print(f"  - {item}")


def main():
    parser = argparse.ArgumentParser(
        description='Script de collecte automatique depuis plusieurs sites',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Exemples:
  %(prog)s                           # Collecte depuis tous les sites actifs
  %(prog)s --sites SOCGEN                # Collecte uniquement depuis SG
  %(prog)s --sites SOCGEN,WISE     # Collecte depuis plusieurs sites
  %(prog)s -v                        # Mode verbeux
        """)

    parser.add_argument('--sites',
                        metavar='SITE1,SITE2',
                        help='Liste de sites séparés par des virgules (ex: SOCGEN,WISE)')
    parser.add_argument('-v', '--verbose',
                        action='store_true',
                        help='Mode verbeux (affiche la sortie de chaque script)')
    parser.add_argument('--auto',
                        action='store_true',
                        help="Ne collecter que les sites 'auto' (ni credential "
                             "ni 2FA) — planifiable en cron, sans humain (#147)")

    args = parser.parse_args()

    # Parser la liste de sites si fournie
    sites_filter = None
    if args.sites:
        sites_filter = [s.strip() for s in args.sites.split(',') if s.strip()]

    # Créer le fetcher et lancer la collecte
    fetcher = ComptaFetcher(sites_filter=sites_filter, verbose=args.verbose,
                            auto_only=args.auto)
    success = fetcher.fetch_all()
    fetcher.print_stats()

    if success:
        sys.exit(0)
    else:
        print("\n❌ La collecte a échoué pour tous les sites")
        sys.exit(1)


if __name__ == "__main__":
    main()
